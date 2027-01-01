"""The agents: one component class, parametrised. Installed into the platform's environment (PyPI by default, a
checkout with --agent-source checkout or --source NAME=PATH_OR_SPEC), then registered with vctl install --enable."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..processes import wait_for
from ..prompts import Question
from .base import Component, Context, NotReady, Status
from .checkouts import EXTRA_CHECKOUTS, ICM_LIBS, MODEL_LIBS, PROTOCOL_PACKAGES, checkout_root, split_extras  # noqa: F401  (ICM_LIBS, MODEL_LIBS: the specs below and the tests)
from .platform_modular import Platform, ensure_checkout_libraries, env_of, record_checkouts, vctl

Q_SOURCE = Question('agent_source', 'Install the agents from PyPI releases (pypi) or from your checkouts under $ICM_MODULES and $VOLTTRON_MODULAR_DRIVERS (checkout)',
                    default='pypi', kind='choice', choices=('pypi', 'checkout'),
                    help='One agent can be taken from elsewhere with --source-<agent> PATH_OR_REQUIREMENT (a directory, a wheel or a pip requirement); that is not asked.')


@dataclass
class AgentSpec:
    name: str
    identity: str
    tag: str
    package: str                      # PyPI distribution (with extras)
    checkout: tuple[str, str]         # (variable, subdirectory)
    description: str
    extra_packages: tuple[str, ...] = ()
    protocol_packages: tuple[str, ...] = ()   # interfaces and proxies of the protocols; best effort, see PROTOCOL_PACKAGES
    wants: tuple[str, ...] = ()
    optional: bool = False


SPECS = [
    AgentSpec('driver', 'platform.driver', 'driver', 'volttron-platform-driver', ('VOLTTRON_MODULAR_DRIVERS', 'platform-driver-agent'),
              'platform driver agent', extra_packages=('volttron-lib-base-driver', 'volttron-lib-fake-driver'), protocol_packages=PROTOCOL_PACKAGES),
    AgentSpec('interop', 'platform.presentation', 'interop', 'interop-cm-presentation-service[discovery,openfmb]', ('ICM_MODULES', 'interoperability_service'),
              'interoperability service agent', extra_packages=ICM_LIBS + MODEL_LIBS),
    AgentSpec('resource-bridge', 'platform.resource_bridge', 'resource_bridge', 'interop-cm-resource-bridge', ('ICM_MODULES', 'resource-bridge'),
              'Resource Bridge agent', extra_packages=ICM_LIBS, wants=('interop', 'driver')),
    AgentSpec('bus-adapter', 'platform.bus_adapter', 'bus_adapter', 'interop-cm-message-bus-adapter', ('ICM_MODULES', 'message-bus-adapter'),
              'message bus adapter agent', extra_packages=ICM_LIBS + ('protocol-proxy', 'protocol-proxy-mqtt'), wants=('broker', 'interop')),
    AgentSpec('rtc', 'icm.rtc', 'rtc', 'interop-cm-realtime-control', ('ICM_MODULES', 'rtc_agent'), 'real-time control agent (optional)', wants=('interop',), optional=True),
    AgentSpec('scheduler', 'platform.scheduler', 'scheduler', 'volttron-scheduler', ('ICM_MODULES', 'scheduler'), 'scheduler agent (optional)', optional=True),
]


class Agent(Component):
    group = 'framework'
    needs = ('platform',)
    step = 2

    def __init__(self, spec: AgentSpec):
        self.spec = spec
        self.name, self.description, self.wants = spec.name, spec.description, spec.wants

    def source_question(self) -> Question:
        # A command-line override (--source-<agent>), never asked: the agent_source question covers the usual cases.
        return Question(f'source_{self.spec.name.replace("-", "_")}', f'Where {self.spec.name} is installed from', default='',
                        help=f'a directory, a wheel or a pip requirement; default: {self.spec.package} from PyPI, or the checkout under ${self.spec.checkout[0]}/{self.spec.checkout[1]}')

    def questions(self):
        return [Q_SOURCE, self.source_question()]

    def resolve_source(self, ctx: Context) -> tuple[str, str]:
        """(pip spec, vctl install source): what pip installs into the venv and what vctl registers."""
        q = self.source_question()
        settled, explicit = ctx.answers.settled(q)
        explicit = explicit if settled else ctx.profile.answers.get(q.key)
        # A directory source keeps the extras of the released spec ("[discovery,openfmb]"): the agent's optional
        # dependencies are the same whichever copy of it is installed, and pip accepts them on an editable path.
        _, extras = split_extras(self.spec.package)
        if explicit:
            path = Path(explicit).expanduser()
            if path.is_dir():
                return f'-e:{path}{extras}', str(path)
            return explicit, explicit if explicit.endswith('.whl') else re.split(r'[\[=<>!~;]', explicit)[0]
        if ctx.answers.ask(Q_SOURCE) == 'checkout':
            root = checkout_root(self.spec.checkout[0])
            if root is None or not (root / self.spec.checkout[1]).is_dir():
                raise NotReady(f'{self.spec.name}: set {self.spec.checkout[0]} to a directory holding {self.spec.checkout[1]}, or pass --{self.source_question().key.replace("_", "-")}')
            path = root / self.spec.checkout[1]
            return f'-e:{path}{extras}', str(path)
        return self.spec.package, re.split(r'[\[=<>!~;]', self.spec.package)[0]

    def install(self, ctx: Context) -> None:
        pip_spec, _ = self.resolve_source(ctx)
        env = env_of(ctx)
        if ctx.profile.answers.get('agent_source') == 'checkout':
            # From checkouts, the libraries must come from the checkouts too, and before the agent: a released copy of
            # the base driver next to a checkout of the platform driver is a version mismatch (the driver then fails at
            # start-up), and a library that has no release yet cannot be resolved by the agent's own install at all.
            # The unreleased libraries come first of all: the base driver's transform column imports interop-cm-lib-transforms.
            ensure_checkout_libraries(ctx, env, ctx.out)
            for package in self.spec.extra_packages:
                variable, subdir = EXTRA_CHECKOUTS.get(package, (None, None))
                root = checkout_root(variable) if variable else None
                base, extras = re.split(r'(?=\[)', package, maxsplit=1) if '[' in package else (package, '')
                if root is not None and (root / subdir).is_dir():
                    env.pip_install([str(root / subdir) + extras], ctx.out, editable=True)
                elif not env.has(base):
                    ctx.out(f'{self.name}: no checkout found for {package} ({variable or "no variable"}); installing it from PyPI')
                    env.pip_install([package], ctx.out)
            # The platform's poetry project must know the library checkouts too, or vctl install's poetry add cannot
            # resolve the agent's requirements on them.
            record_checkouts(ctx, env, ctx.out)
        if pip_spec.startswith('-e:'):
            env.pip_install([pip_spec[3:]], ctx.out, editable=True)
        else:
            env.pip_install([pip_spec], ctx.out)
        if ctx.profile.answers.get('agent_source') != 'checkout':
            missing = [p for p in self.spec.extra_packages if not env.has(re.split(r'\[', p)[0])]
            if missing:
                env.pip_install(missing, ctx.out)
        self._install_protocols(ctx, env)
        if env.has_exe('protocol-proxy-manifests'):
            env.run(['protocol-proxy-manifests', 'export'], check=False)
        ctx.out(f'{self.name}: installed in {env.path}')

    def _install_protocols(self, ctx: Context, env) -> None:
        """The protocol interfaces and proxies: from their checkouts in checkout mode, else from PyPI; failures reported."""
        from_checkouts = ctx.profile.answers.get('agent_source') == 'checkout'
        for package in self.spec.protocol_packages:
            variable, subdir = EXTRA_CHECKOUTS.get(package, (None, None))
            root = checkout_root(variable) if (from_checkouts and variable) else None
            try:
                if root is not None and (root / subdir).is_dir():
                    env.pip_install([str(root / subdir)], ctx.out, editable=True)
                elif not env.has(package):
                    env.pip_install([package], ctx.out)
            except Exception as e:      # the driver runs without this protocol; its devices will say what is missing
                ctx.out(f'{self.name}: {package} not installed ({str(e).strip().splitlines()[-1][:160]}); devices of that protocol will not start')

    def registered(self, ctx: Context) -> str | None:
        """'running', 'stopped' or None when vctl does not list the identity (or the platform is down)."""
        done = vctl(ctx, 'status', check=False, timeout=60)
        if done.returncode != 0:
            return None
        for line in done.stdout.splitlines():
            if re.search(rf'\s{re.escape(self.spec.identity)}\s', line):
                return 'running' if 'running' in line else 'stopped'
        return None

    def start(self, ctx: Context) -> None:
        if not Platform().process(ctx).running():
            raise NotReady('the platform is not running')
        state = self.registered(ctx)
        if state is None:
            _, source = self.resolve_source(ctx)
            ctx.out(f'{self.name}: vctl install {source} as {self.spec.identity}')
            vctl(ctx, 'install', source, '--vip-identity', self.spec.identity, '--tag', self.spec.tag, '--start', '--enable', timeout=900)
        elif state == 'stopped':
            vctl(ctx, 'start', '--tag', self.spec.tag)
        if not wait_for(lambda: self.registered(ctx) == 'running', 120, 2):
            raise NotReady(f'{self.spec.identity} did not reach running:\n{vctl(ctx, "status", check=False).stdout}')
        ctx.out(f'{self.name}: {self.spec.identity} running')

    def stop(self, ctx: Context) -> None:
        if self.registered(ctx) == 'running':
            vctl(ctx, 'stop', '--tag', self.spec.tag, check=False)
            ctx.out(f'{self.name}: stopped')

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        if not installed:
            return Status(False, False, '')
        if not Platform().process(ctx).running():
            return Status(True, False, f'{self.spec.identity} (platform down)')
        state = self.registered(ctx)
        return Status(True, state == 'running', self.spec.identity + ('' if state else ' (not registered)'))

    def logs(self, ctx: Context, lines: int = 40) -> str:
        text = Platform().logs(ctx, 4000)
        return ''.join(l for l in text.splitlines(keepends=True) if self.spec.identity in l or self.spec.tag in l)[-lines * 200:]


def agent_components() -> list[Agent]:
    return [Agent(spec) for spec in SPECS]
