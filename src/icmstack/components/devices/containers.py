"""The container devices: the IEEE 1815.2 reference outstation and control station, the GridAPPS-D Go 2030.5 server
and DER client. The outstation and the Go server are devices the platform's drivers talk to (client role); the
control station and the Go client talk to devices the platform serves (served role), so those two need a served device
registered first and `register` writes that served device."""
from __future__ import annotations

import json
from pathlib import Path

from ...devices import dnp3_tool, sep2
from ...processes import docker_available, owner_labels, port_open, wait_for
from ...prompts import Question
from ..base import Component, Context, NotReady, Status
from ...site import Q_NOMINAL_FREQUENCY

DATA = Path(__file__).resolve().parents[2] / 'data'
DRIVER, SERVICE = 'platform.driver', 'platform.presentation'


def _declared(name: str) -> dict:
    return json.loads((DATA / 'service' / f'{name}.presentation.json').read_text())


def _register_device(ctx: Context, topic: str, registry_file: str, registry_name: str, driver_type: str, remote: dict, declaration: str, served: bool) -> str:
    """Registry, device entry and canonical resource (format and transforms from the bundled declaration)."""
    from ...platform_config import canonical_mapping, device_entry, merge_service_config, store_csv, store_json
    from ...site import device_parameters
    spec = _declared(declaration)
    fmt = spec['served_format'] if served else spec['client_format']
    store_csv(ctx, DRIVER, f'registry_configs/{registry_name}', DATA / 'registries' / registry_file)
    entry = device_entry(driver_type, registry_name, {**(spec.get('served_remote') or {} if served else {}), **remote})
    if served and spec.get('served_equipment_specific_fields'):
        # how many curves and schedules the outstation stores behind its edit buffers (tools/generate_dnp3_served.py)
        entry['equipment_specific_fields'] = spec['served_equipment_specific_fields']
    store_json(ctx, DRIVER, f'devices/{topic}', entry)
    transforms = [t for t in spec['transforms'] if fmt in (t.get('input_format'), t.get('output_format'))]
    merge_service_config(ctx, SERVICE, {fmt: spec['formats'][fmt]}, transforms, [canonical_mapping(topic, fmt, parameters=device_parameters(ctx))])
    return fmt


def _platform_up(ctx: Context) -> None:
    from ..platform_modular import Platform
    if not Platform().process(ctx).running():
        raise NotReady('the platform is not running')


def _device_registered(ctx: Context, topic: str) -> bool:
    from ...platform_config import list_entries
    return f'devices/{topic}' in list_entries(ctx, DRIVER)


class ContainerDevice(Component):
    group = 'device'
    step = 4

    def container_name(self, ctx: Context) -> str:
        return f'icmstack-{ctx.profile.name}-{self.name}'

    def check_docker(self) -> None:
        if not docker_available():
            raise NotReady(f'{self.name}: docker is not available')


# ---------------------------------------------------------------- DNP3
class Dnp3Base(ContainerDevice):
    def check_tool(self) -> None:
        self.check_docker()
        ok, why = dnp3_tool.available()
        if not ok:
            raise NotReady(f'{self.name}: {why}')

    def container(self, ctx: Context, profile: dict) -> dnp3_tool.Container:
        return dnp3_tool.Container(self.container_name(ctx), profile, ctx.profile.dir / 'dnp3', labels=owner_labels(ctx.profile))

    def running(self, ctx: Context) -> bool:
        return sep2.container_running(self.container_name(ctx))

    def stop(self, ctx: Context) -> None:
        if sep2.container_stop(self.container_name(ctx)):
            ctx.out(f'{self.name}: stopped')

    def logs(self, ctx: Context, lines: int = 40) -> str:
        if not self.running(ctx):
            return f'{self.name} is not running; icmstack start {self.name}'    # docker's "No such container" says less
        return dnp3_tool.ANSI.sub('', sep2.container_logs(self.container_name(ctx), lines))


class Dnp3Outstation(Dnp3Base):
    name = 'dnp3-outstation'
    description = 'IEEE 1815.2 reference outstation (docker): the DNP3 device the platform polls'
    Q_PORT = Question('dnp3_port', 'DNP3 outstation port', default=20000, kind='int')
    Q_OUT = Question('dnp3_outstation_address', 'DNP3 outstation address', default=1, kind='int')
    Q_MASTER = Question('dnp3_master_address', 'DNP3 master address', default=2, kind='int')
    Q_W = Question('dnp3_w', 'Active power the outstation reports (AI 537), empty for the profile\'s zeros', default=4200.0, kind='float')
    Q_HZ = Question('dnp3_hz', 'Frequency the outstation reports (AI 536)', default=60.0, kind='float')
    Q_TOPIC = Question('dnp3_topic', 'Topic of the DNP3 outstation in the platform (devices/<topic>, used by register)', default='icm/dnp3/der')

    def questions(self):
        return [self.Q_PORT, self.Q_OUT, self.Q_MASTER, self.Q_W, self.Q_HZ, self.Q_TOPIC, Q_NOMINAL_FREQUENCY]

    def install(self, ctx: Context) -> None:
        self.check_tool()
        for q in (self.Q_PORT, self.Q_OUT, self.Q_MASTER, self.Q_W, self.Q_HZ):
            ctx.answers.ask(q)

    def start(self, ctx: Context) -> None:
        if self.running(ctx):
            ctx.out(f'{self.name}: already running'); return
        self.check_tool()
        a = ctx.profile.answers
        profile = dnp3_tool.with_stimulus(dnp3_tool.load_profile(), {537: float(a['dnp3_w']), 536: float(a['dnp3_hz'])} if a.get('dnp3_w') is not None else {})
        dnp3_tool.start_outstation(self.container(ctx, profile), int(a['dnp3_port']), int(a['dnp3_outstation_address']), int(a['dnp3_master_address']))
        ctx.out(f'{self.name}: 127.0.0.1:{a["dnp3_port"]}, outstation {a["dnp3_outstation_address"]}, master {a["dnp3_master_address"]}')

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        return Status(installed, self.running(ctx) if installed else False, f'127.0.0.1:{ctx.profile.answers.get("dnp3_port")}' if installed else '')

    def connection_details(self, ctx: Context) -> str:
        a = ctx.profile.answers
        return (f'dnp3-outstation: DNP3 TCP 127.0.0.1:{a.get("dnp3_port", 20000)}, outstation address {a.get("dnp3_outstation_address", 1)}, '
                f'master address {a.get("dnp3_master_address", 2)}; registry {DATA / "registries" / "dnp3_der.dnp3.csv"} (1815.2 DER profile, AO variation 1); '
                f'suggested topic {a.get("dnp3_topic", self.Q_TOPIC.default)}')

    def register(self, ctx: Context) -> None:
        _platform_up(ctx)
        for q in self.questions():
            ctx.answers.ask(q)
        a = ctx.profile.answers
        topic = a['dnp3_topic'].strip('/')
        fmt = _register_device(ctx, topic, 'dnp3_der.dnp3.csv', 'dnp3_der.csv', 'dnp3', {
            'outstation_ip': '127.0.0.1', 'port': int(a['dnp3_port']), 'response_timeout': 5, 'integrity_poll_interval': 0,
            'master_id': int(a['dnp3_master_address']), 'outstation_id': int(a['dnp3_outstation_address'])}, 'dnp3_der', served=False)
        ctx.out(f'dnp3-outstation: registered as devices/{topic} (registry dnp3_der.csv, resource {topic} in format {fmt})')


class Dnp3Master(Dnp3Base):
    name = 'dnp3-master'
    after_register = True
    description = 'IEEE 1815.2 reference control station (docker): polls the outstation the platform serves'
    needs = ('driver',)
    Q_PORT = Question('dnp3_served_port', 'Port of the outstation the platform serves', default=20001, kind='int')
    Q_OUT = Question('dnp3_served_outstation_address', 'Served outstation address', default=1, kind='int')
    Q_MASTER = Question('dnp3_served_master_address', 'Served master address', default=2, kind='int')
    Q_TOPIC = Question('dnp3_served_topic', 'Topic of the outstation the platform serves for the control station (devices/<topic>)', default='icm/dnp3/served')
    Q_LIMIT = Question('dnp3_master_limit', 'Active power limit (%) the control station keeps writing to AO 87, empty: it only reads', default='')
    Q_VOLT_VAR = Question('dnp3_master_volt_var', 'Volt-Var curve the control station writes as curve 1 and points Volt-Var at: V:Var pairs, volts and '
                          'percent of maximum VArs, e.g. 221:44,235:0,245:0,259:-44; empty: none', default='')
    Q_VREF = Question('dnp3_master_vref', 'Reference voltage (V) the control station writes to AO 0 with a Volt-Var curve: the '
                      'outstation\'s nominal voltage, against which X values in volts are read', default=240.0, kind='float')

    def questions(self):
        return [self.Q_PORT, self.Q_OUT, self.Q_MASTER, self.Q_TOPIC, self.Q_LIMIT, self.Q_VOLT_VAR, self.Q_VREF, Q_NOMINAL_FREQUENCY]

    def install(self, ctx: Context) -> None:
        self.check_tool()
        for q in self.questions():
            ctx.answers.ask(q)

    def start(self, ctx: Context) -> None:
        if self.running(ctx):
            ctx.out(f'{self.name}: already running'); return
        self.check_tool()
        a = ctx.profile.answers
        topic = a['dnp3_served_topic'].strip('/')
        if not _device_registered(ctx, topic):
            raise NotReady(f'dnp3-master: no served outstation at devices/{topic}; run icmstack register dnp3-master first')
        if not wait_for(lambda: port_open('127.0.0.1', int(a['dnp3_served_port'])), 30):
            raise NotReady(f'dnp3-master: nothing listens on 127.0.0.1:{a["dnp3_served_port"]}; is the driver\'s served outstation up?')
        profile = dnp3_tool.load_profile()
        limit, volt_var = a.get('dnp3_master_limit'), a.get('dnp3_master_volt_var')
        if limit not in (None, '') or volt_var not in (None, ''):
            # Reads only the points the writes need: AO 87 (the active power limit) to the given value; the Volt-Var curve
            # through the edit buffer as curve 1, with Volt-Var pointed at it (AO 217 via AI 297) and enabled (BO 29 via BI 81),
            # and the reference voltage (AO 0 via AI 29) the curve's X values in volts are relative to (IEEE 1815.2 Table 52).
            ai, ao, bi, bo = {148, 69}, {87}, {69}, {17}
            curve_points, targets = [], {}
            if volt_var not in (None, ''):
                curve_points = dnp3_tool.parse_curve(str(volt_var))
                # the curve index and its read-back, and the edit buffer the curve writer needs: selector, header, pairs
                ai |= {297, 29} | dnp3_tool.curve_buffer_indexes('AI', len(curve_points))
                ao |= {217, 0} | dnp3_tool.curve_buffer_indexes('AO', len(curve_points))
                targets[0] = float(a.get('dnp3_master_vref') or self.Q_VREF.default)
            if limit not in (None, ''):
                targets[87] = float(limit)
            profile = dnp3_tool.trimmed(profile, ai=ai, ao=ao, bi=bi, bo=bo)
            if targets:
                profile = dnp3_tool.with_stimulus(profile, ao_targets=targets)
            if volt_var not in (None, ''):
                profile = dnp3_tool.with_volt_var_curve(profile, curve_points, template=dnp3_tool.load_profile()['AI']['curves'][0])
        dnp3_tool.start_control_station(self.container(ctx, profile), int(a['dnp3_served_port']),
                                        int(a['dnp3_served_outstation_address']), int(a['dnp3_served_master_address']))
        extras = [f'writing AO 87 = {limit}' if limit not in (None, '') else '',
                  f'writing Volt-Var curve 1 = {volt_var} with AO 0 = {a.get("dnp3_master_vref") or self.Q_VREF.default} V' if volt_var not in (None, '') else '']
        ctx.out(f'{self.name}: polling 127.0.0.1:{a["dnp3_served_port"]}' + ''.join(f', {e}' for e in extras if e))

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        return Status(installed, self.running(ctx) if installed else False, f'-> 127.0.0.1:{ctx.profile.answers.get("dnp3_served_port")}' if installed else '')

    def connection_details(self, ctx: Context) -> str:
        a = ctx.profile.answers
        return (f'dnp3-master: polls a served outstation on 127.0.0.1:{a.get("dnp3_served_port", 20001)} (outstation {a.get("dnp3_served_outstation_address", 1)}, '
                f'master {a.get("dnp3_served_master_address", 2)}); served registry {DATA / "registries" / "dnp3_der_served.dnp3.csv"}; topic {a.get("dnp3_served_topic", self.Q_TOPIC.default)}')

    def register(self, ctx: Context) -> None:
        """The served device: the platform's driver as a DNP3 outstation on the port the control station polls."""
        _platform_up(ctx)
        for q in self.questions():
            ctx.answers.ask(q)
        a = ctx.profile.answers
        topic = a['dnp3_served_topic'].strip('/')
        fmt = _register_device(ctx, topic, 'dnp3_der_served.dnp3.csv', 'dnp3_der_served.csv', 'dnp3', {
            'driver_role': 'outstation', 'bind_host': '127.0.0.1', 'port': int(a['dnp3_served_port']),
            'master_id': int(a['dnp3_served_master_address']), 'outstation_id': int(a['dnp3_served_outstation_address'])}, 'dnp3_der', served=True)
        ctx.out(f'dnp3-master: served outstation registered as devices/{topic} (format {fmt}); the driver binds 127.0.0.1:{a["dnp3_served_port"]}')


class Dnp3TestUi(Dnp3Base):
    """The IEEE 1815.2 test tool's own UI (profile editor and test runner) beside the showroom, with a pair of devices
    of its own. The reference parties the UI starts use DNP3 addresses outstation 1024 and master 1 (the binaries'
    defaults; the UI passes none), and the UI starts its own outstation for any loopback address it is given as
    127.0.0.1. So:

    - its control station tests a served outstation bound to 127.0.0.2 (loopback, but not the address the UI takes
      for "start the reference outstation"), with addresses 1024/1: ``dnp3_ui_served_topic``;
    - the platform polls the outstation the UI starts when the device under test is a control station: a client
      device at 127.0.0.1:``dnp3_ui_outstation_port``, addresses 1024/1: ``dnp3_ui_topic``.

    Both are registered by ``icmstack register dnp3-test-ui``, apart from dnp3-outstation's and dnp3-master's, so the
    showroom's own parties keep running. The UI's containers build into a volume of their own
    (data/test_tool/showroom.compose.yml)."""
    name = 'dnp3-test-ui'
    after_register = True
    description = 'IEEE 1815.2 test tool UI (docker compose): profile editor and test runner against the platform\'s DNP3 devices'
    needs = ('driver',)
    OUTSTATION_ADDRESS, MASTER_ADDRESS = 1024, 1          # the reference binaries' defaults, which the UI uses
    SERVED_HOST = '127.0.0.2'
    Q_PORT = Question('dnp3_ui_port', 'Port of the test tool UI in the browser', default=3000, kind='int')
    Q_API_PORT = Question('dnp3_ui_api_port', 'Port of the test tool UI\'s backend', default=8025, kind='int')
    Q_SERVED_PORT = Question('dnp3_ui_served_port', 'Port of the outstation the platform serves for the UI\'s control station', default=20002, kind='int')
    Q_SERVED_TOPIC = Question('dnp3_ui_served_topic', 'Topic of that served outstation (devices/<topic>)', default='icm/dnp3/ui-served')
    Q_OUTSTATION_PORT = Question('dnp3_ui_outstation_port', 'Port the UI\'s reference outstation listens on (enter it in the UI)', default=20010, kind='int')
    Q_TOPIC = Question('dnp3_ui_topic', 'Topic of the UI\'s reference outstation in the platform (devices/<topic>)', default='icm/dnp3/ui-der')
    OVERRIDE = DATA / 'test_tool' / 'showroom.compose.yml'

    def questions(self):
        return [self.Q_PORT, self.Q_API_PORT, self.Q_SERVED_PORT, self.Q_SERVED_TOPIC, self.Q_OUTSTATION_PORT, self.Q_TOPIC, Q_NOMINAL_FREQUENCY]

    def _compose(self, ctx: Context, *args: str, check: bool = True):
        import os
        import subprocess
        from ...processes import OWNER_LABEL
        repo = dnp3_tool.tool_repo()
        a = ctx.profile.answers
        env = {**os.environ, 'ICM_TEST_UI_PREFIX': self.container_name(ctx), 'ICM_OWNER_LABEL': f'{OWNER_LABEL}={ctx.profile.dir.parent}',
               'ICM_TEST_UI_PORT': str(a.get('dnp3_ui_port', self.Q_PORT.default)),
               'ICM_TEST_UI_API_PORT': str(a.get('dnp3_ui_api_port', self.Q_API_PORT.default)),
               'HOST_UID': str(os.getuid()), 'HOST_GID': str(os.getgid())}
        cmd = ['docker', 'compose', '-p', self.container_name(ctx), '-f', str(repo / 'docker-compose.dev.yml'), '-f', str(self.OVERRIDE), *args]
        done = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if check and done.returncode != 0:
            raise RuntimeError(f'{self.name}: docker compose {" ".join(args)} failed: {(done.stderr or done.stdout).strip()[-800:]}')
        return done

    def install(self, ctx: Context) -> None:
        self.check_tool()
        for q in self.questions():
            ctx.answers.ask(q)

    def running(self, ctx: Context) -> bool:
        return sep2.container_running(f'{self.container_name(ctx)}-backend') and sep2.container_running(f'{self.container_name(ctx)}-frontend')

    def start(self, ctx: Context) -> None:
        if self.running(ctx):
            ctx.out(f'{self.name}: already running'); return
        self.check_tool()
        a = ctx.profile.answers
        for port in (int(a['dnp3_ui_port']), int(a['dnp3_ui_api_port'])):
            if port_open('127.0.0.1', port):
                raise NotReady(f'{self.name}: port {port} is already in use (the tool\'s own `make dev`?); stop that or choose another port')
        ctx.out(f'{self.name}: starting; the first start compiles the tool (several minutes), later ones take seconds')
        self._compose(ctx, 'up', '-d', '--no-build')
        if not wait_for(lambda: port_open('127.0.0.1', int(a['dnp3_ui_port'])), 900, interval=2):
            raise NotReady(f'{self.name}: the UI did not come up on 127.0.0.1:{a["dnp3_ui_port"]}; icmstack logs {self.name}')
        ctx.out(f'{self.name}: http://127.0.0.1:{a["dnp3_ui_port"]}')

    def stop(self, ctx: Context) -> None:
        existed = sep2.container_running(f'{self.container_name(ctx)}-backend') or sep2.container_running(f'{self.container_name(ctx)}-frontend')
        if dnp3_tool.tool_repo() is not None:
            self._compose(ctx, 'down', check=False)            # keeps the build volume: the next start is quick
        for part in ('frontend', 'backend'):
            sep2.container_stop(f'{self.container_name(ctx)}-{part}')
        if existed:
            ctx.out(f'{self.name}: stopped')

    def logs(self, ctx: Context, lines: int = 40) -> str:
        if not self.running(ctx):
            return f'{self.name} is not running; icmstack start {self.name}'
        return dnp3_tool.ANSI.sub('', ''.join(sep2.container_logs(f'{self.container_name(ctx)}-{part}', lines) for part in ('backend', 'frontend')))

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        return Status(installed, self.running(ctx) if installed else False, f'http://127.0.0.1:{ctx.profile.answers.get("dnp3_ui_port")}' if installed else '')

    def connection_details(self, ctx: Context) -> str:
        a = ctx.profile.answers
        return (f'dnp3-test-ui: http://127.0.0.1:{a.get("dnp3_ui_port", 3000)}. Device under test "outstation": IP {self.SERVED_HOST}, '
                f'port {a.get("dnp3_ui_served_port", 20002)} (devices/{a.get("dnp3_ui_served_topic", self.Q_SERVED_TOPIC.default)}). '
                f'Device under test "control station": the UI\'s outstation on 127.0.0.1:{a.get("dnp3_ui_outstation_port", 20010)}, '
                f'polled as devices/{a.get("dnp3_ui_topic", self.Q_TOPIC.default)}. DNP3 addresses outstation {self.OUTSTATION_ADDRESS}, master {self.MASTER_ADDRESS}.')

    def register(self, ctx: Context) -> None:
        """The UI's two devices: a served outstation for its control station, and a client of its outstation."""
        _platform_up(ctx)
        for q in self.questions():
            ctx.answers.ask(q)
        a = ctx.profile.answers
        served = a['dnp3_ui_served_topic'].strip('/')
        fmt = _register_device(ctx, served, 'dnp3_der_served.dnp3.csv', 'dnp3_der_served.csv', 'dnp3', {
            'driver_role': 'outstation', 'bind_host': self.SERVED_HOST, 'port': int(a['dnp3_ui_served_port']),
            'master_id': self.MASTER_ADDRESS, 'outstation_id': self.OUTSTATION_ADDRESS}, 'dnp3_der', served=True)
        ctx.out(f'{self.name}: served outstation registered as devices/{served} (format {fmt}); the driver binds {self.SERVED_HOST}:{a["dnp3_ui_served_port"]}')
        client = a['dnp3_ui_topic'].strip('/')
        fmt = _register_device(ctx, client, 'dnp3_der.dnp3.csv', 'dnp3_der.csv', 'dnp3', {
            'outstation_ip': '127.0.0.1', 'port': int(a['dnp3_ui_outstation_port']), 'response_timeout': 5, 'integrity_poll_interval': 0,
            'master_id': self.MASTER_ADDRESS, 'outstation_id': self.OUTSTATION_ADDRESS}, 'dnp3_der', served=False)
        ctx.out(f'{self.name}: the UI\'s outstation registered as devices/{client} (format {fmt}); it answers once a UI test with a '
                f'control station under test is running on port {a["dnp3_ui_outstation_port"]}')


# ---------------------------------------------------------------- IEEE 2030.5
class Sep2Base(ContainerDevice):
    def check_docker(self) -> None:
        super().check_docker()
        try:
            import cryptography  # noqa: F401
        except ImportError:
            raise NotReady(f'{self.name}: the cryptography package is missing in icmstack\'s environment (it reads the 2030.5 certificates): '
                           'pip install cryptography, or pip install "icmstack[devices]"')

    def cert_dir(self, ctx: Context) -> Path:
        return ctx.profile.dir / 'sep2' / 'tls'

    def certs(self, ctx: Context) -> dict[str, Path]:
        self.check_docker()
        present = sep2.images_present()
        if not present[sep2.SERVER_IMAGE]:
            raise NotReady(f'{self.name}: docker image {sep2.SERVER_IMAGE} is missing (built from the GridAPPS-D server repository with the 2030.5 driver\'s Dockerfile.e2e)')
        return sep2.generate_certs(self.cert_dir(ctx))

    def running(self, ctx: Context) -> bool:
        return sep2.container_running(self.container_name(ctx))

    def stop(self, ctx: Context) -> None:
        if sep2.container_stop(self.container_name(ctx)):
            ctx.out(f'{self.name}: stopped')

    def logs(self, ctx: Context, lines: int = 40) -> str:
        if not self.running(ctx):
            return f'{self.name} is not running; icmstack start {self.name}'
        return sep2.container_logs(self.container_name(ctx), lines)


class Sep2Server(Sep2Base):
    name = 'sep2-server'
    description = 'GridAPPS-D Go 2030.5 utility server (docker): the server the platform\'s DER client talks to'
    Q_PORT = Question('sep2_port', '2030.5 server port', default=9443, kind='int')
    Q_ADMIN = Question('sep2_admin_port', '2030.5 server admin API port', default=9444, kind='int')
    Q_NOTIFY = Question('sep2_notify_port', 'Port the platform\'s client listens on for notifications', default=9445, kind='int')
    Q_TOPIC = Question('sep2_topic', 'Topic of the 2030.5 server as a device in the platform (devices/<topic>, used by register)', default='icm/sep2/der')

    def questions(self):
        return [self.Q_PORT, self.Q_ADMIN, self.Q_NOTIFY, self.Q_TOPIC, Q_NOMINAL_FREQUENCY]

    def install(self, ctx: Context) -> None:
        for q in (self.Q_PORT, self.Q_ADMIN, self.Q_NOTIFY):
            ctx.answers.ask(q)
        certs = self.certs(ctx)
        ctx.out(f'sep2-server: certificates in {self.cert_dir(ctx)} (CA, server, device "volttron", device "goclient", notify receiver)')

    def start(self, ctx: Context) -> None:
        if self.running(ctx):
            ctx.out(f'{self.name}: already running'); return
        certs = self.certs(ctx)
        a = ctx.profile.answers
        lfdi = sep2.lfdi_from_cert(certs['device_cert'])
        fixture = ctx.profile.dir / 'sep2' / 'fixture' / 'boot.yaml'
        sep2.write_fixture(fixture, lfdi, sep2.sfdi_from_lfdi(lfdi))
        sep2.start_server(self.container_name(ctx), self.cert_dir(ctx), fixture, int(a['sep2_port']), int(a['sep2_admin_port']), ctx.profile.dir / 'sep2' / 'capture', labels=owner_labels(ctx.profile))
        ctx.out(f'{self.name}: https://127.0.0.1:{a["sep2_port"]} (admin http://127.0.0.1:{a["sep2_admin_port"]}), end device LFDI {lfdi}')

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        return Status(installed, self.running(ctx) if installed else False, f'https://127.0.0.1:{ctx.profile.answers.get("sep2_port")}' if installed else '')

    def connection_details(self, ctx: Context) -> str:
        a, c = ctx.profile.answers, sep2.certificate_paths(self.cert_dir(ctx))
        return (f'sep2-server: https://127.0.0.1:{a.get("sep2_port", 9443)}; client certificate {c["device_cert"]}, key {c["device_key"]}, CA {c["ca"]}; '
                f'notification receiver 127.0.0.1:{a.get("sep2_notify_port", 9445)} with {c["notify_cert"]} / {c["notify_key"]}; '
                f'registry {DATA / "registries" / "sep2_pv.ieee2030_5.csv"}; suggested topic {a.get("sep2_topic", self.Q_TOPIC.default)}')

    def register(self, ctx: Context) -> None:
        _platform_up(ctx)
        for q in self.questions():
            ctx.answers.ask(q)
        a, c = ctx.profile.answers, sep2.certificate_paths(self.cert_dir(ctx))
        if not c['device_cert'].exists():
            self.certs(ctx)
        topic = a['sep2_topic'].strip('/')
        fmt = _register_device(ctx, topic, 'sep2_pv.ieee2030_5.csv', 'sep2_pv.csv', 'ieee2030_5', {
            'server_url': f'https://127.0.0.1:{a["sep2_port"]}', 'cert_path': str(c['device_cert']), 'key_path': str(c['device_key']), 'ca_path': str(c['ca']),
            'description': 'ICM',    # what the client registers as its EndDevice description; the driver's own default names the platform
            'subscribe': True, 'notify_host': '127.0.0.1', 'notify_bind_host': '127.0.0.1', 'notify_port': int(a['sep2_notify_port']),
            'notify_cert_path': str(c['notify_cert']), 'notify_key_path': str(c['notify_key']), 'poll_rate_floor': 1, 'poll_rate_ceiling': 5,
            'response_timeout': 10}, 'sep2_pv', served=False)
        ctx.out(f'sep2-server: registered as devices/{topic} (registry sep2_pv.csv, resource {topic} in format {fmt})')

    def create_control(self, ctx: Context, max_lim_w: int) -> str:
        return sep2.create_control(int(ctx.profile.answers['sep2_admin_port']), max_lim_w)


class Sep2Client(Sep2Base):
    name = 'sep2-client'
    after_register = True
    description = 'GridAPPS-D Go 2030.5 DER client (docker): registers with the server the platform serves'
    needs = ('driver',)
    Q_PORT = Question('sep2_served_port', 'Port of the 2030.5 server the platform serves', default=9446, kind='int')
    Q_PIN = Question('sep2_served_pin', 'Registration PIN', default=111115, kind='int')
    Q_NOTIFY = Question('sep2_client_notify_port', 'Port the Go client listens on for notifications', default=9447, kind='int')
    Q_TOPIC = Question('sep2_served_topic', 'Topic of the 2030.5 server the platform serves for the Go client (devices/<topic>)', default='icm/sep2/served')

    def questions(self):
        return [self.Q_PORT, self.Q_PIN, self.Q_NOTIFY, self.Q_TOPIC, Q_NOMINAL_FREQUENCY]

    def install(self, ctx: Context) -> None:
        for q in self.questions():
            ctx.answers.ask(q)
        self.certs(ctx)
        if not sep2.images_present()[sep2.CLIENT_IMAGE]:
            raise NotReady(f'{self.name}: docker image {sep2.CLIENT_IMAGE} is missing (built from the GridAPPS-D client repository)')

    def start(self, ctx: Context) -> None:
        if self.running(ctx):
            ctx.out(f'{self.name}: already running'); return
        a = ctx.profile.answers
        topic = a['sep2_served_topic'].strip('/')
        if not _device_registered(ctx, topic):
            raise NotReady(f'sep2-client: no served 2030.5 server at devices/{topic}; run icmstack register sep2-client first')
        if not wait_for(lambda: port_open('127.0.0.1', int(a['sep2_served_port'])), 60):
            raise NotReady(f'sep2-client: nothing listens on 127.0.0.1:{a["sep2_served_port"]}; is the driver\'s served 2030.5 server up?')
        sep2.start_client(self.container_name(ctx), self.cert_dir(ctx), f'https://127.0.0.1:{a["sep2_served_port"]}', int(a['sep2_served_pin']), int(a['sep2_client_notify_port']), labels=owner_labels(ctx.profile))
        ctx.out(f'{self.name}: registering with https://127.0.0.1:{a["sep2_served_port"]} (PIN {a["sep2_served_pin"]})')

    def status(self, ctx: Context) -> Status:
        installed = ctx.profile.is_installed(self.name)
        return Status(installed, self.running(ctx) if installed else False, f'-> https://127.0.0.1:{ctx.profile.answers.get("sep2_served_port")}' if installed else '')

    def connection_details(self, ctx: Context) -> str:
        a, c = ctx.profile.answers, sep2.certificate_paths(self.cert_dir(ctx))
        lfdi = sep2.lfdi_from_cert(c['goclient_cert']) if c['goclient_cert'].exists() else '(certificates not generated yet)'
        return (f'sep2-client: connects to a served server on https://127.0.0.1:{a.get("sep2_served_port", 9446)} with PIN {a.get("sep2_served_pin", 111115)}; '
                f'its LFDI {lfdi}; served registry {DATA / "registries" / "sep2_pv_served.ieee2030_5.csv"}; topic {a.get("sep2_served_topic", self.Q_TOPIC.default)}')

    def register(self, ctx: Context) -> None:
        """The served device: the platform's driver as a 2030.5 server expecting the Go client's LFDI and PIN."""
        _platform_up(ctx)
        for q in self.questions():
            ctx.answers.ask(q)
        c = self.certs(ctx)
        a = ctx.profile.answers
        topic = a['sep2_served_topic'].strip('/')
        state_dir = ctx.profile.dir / 'sep2' / 'state'; state_dir.mkdir(parents=True, exist_ok=True)
        fmt = _register_device(ctx, topic, 'sep2_pv_served.ieee2030_5.csv', 'sep2_pv_served.csv', 'ieee2030_5', {
            'driver_role': 'server', 'bind_host': '127.0.0.1', 'port': int(a['sep2_served_port']), 'cert_path': str(c['server_cert']),
            'key_path': str(c['server_key']), 'ca_path': str(c['ca']), 'client_lfdi': sep2.lfdi_from_cert(c['goclient_cert']),
            'client_pin': int(a['sep2_served_pin']), 'poll_rate': 2, 'immediate_control_duration': 120, 'state_dir': str(state_dir)}, 'sep2_pv', served=True)
        ctx.out(f'sep2-client: served 2030.5 server registered as devices/{topic} (format {fmt}); the driver binds 127.0.0.1:{a["sep2_served_port"]}')
