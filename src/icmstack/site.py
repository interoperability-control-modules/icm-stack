"""Facts about the site that icmstack records on the resources it registers."""
from __future__ import annotations

from .prompts import Question

#: Recorded on every device resource icmstack registers (its parameters): the conversions at the IEC 61850 hub need
#: the nominal frequency to turn the deadbands SunSpec, IEEE 2030.5, IEEE 1547 and OpenFMB carry into the 7-420
#: start frequencies, and those formats do not carry it.
Q_NOMINAL_FREQUENCY = Question('nominal_frequency', 'Nominal grid frequency of the site in Hz (60 in North America, 50 in most other regions)',
                               default=60.0, kind='float',
                               validate=lambda v: None if 40 <= float(v) <= 70 else 'a grid frequency between 40 and 70 Hz')


def device_parameters(ctx) -> dict:
    """The static parameters icmstack gives a device resource it registers."""
    return {'nominal_frequency': float(ctx.answers.ask(Q_NOMINAL_FREQUENCY))}
