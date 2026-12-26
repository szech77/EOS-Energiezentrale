"""Measured values the Energiezentrale owns, written to the EOS measurement store.

EOS takes the initial SoC of every battery and electric vehicle for its optimisation from the
measurement "<device_id>-soc-factor" and assumes 0 % without a fresh value. Charge and
discharge power describe the device's operating point. Only values this integration has
validated are sent; a missing or invalid value is never replaced by zero.
"""
from dataclasses import dataclass
import logging
from math import inf, isfinite
from urllib.error import HTTPError

_LOGGER = logging.getLogger(__name__)

# Every key is refreshed at least this often, so EOS always finds a recent value.
SYNC_INTERVAL_S = 60
# A SoC change of at least this factor is sent at once (one percentage point).
SOC_STEP = 0.01
# The accepted keys follow the EOS device configuration; re-read them now and then.
KEYS_INTERVAL_S = 900
# While EOS computes, a slow EOS may not answer; a write then waits at most this long.
CALCULATING_TIMEOUT_S = 5


@dataclass(frozen=True)
class Sample:
    key: str
    value: float


def device_samples(resource, *, soc=None, charge_w=None, discharge_w=None):
    """EOS measurement samples of one battery or vehicle resource from validated readings.

    ``soc`` is in percent (0–100); EOS stores it as a factor. Powers are in W and not negative.
    """
    if not isinstance(resource, str) or not resource:
        return []
    result = []
    if _finite(soc) and 0 <= soc <= 100:
        result.append(Sample(f'{resource}-soc-factor', round(soc / 100, 4)))
    for suffix, watts in (('charge-power-w', charge_w), ('discharge-power-w', discharge_w)):
        if _finite(watts) and watts >= 0:
            result.append(Sample(f'{resource}-{suffix}', round(watts, 1)))
    return result


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def timed_out(error):
    """A request that got no answer in time, also when urllib wraps the timeout."""
    return isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError)


class MeasurementSync:
    """Send due samples to EOS; keys EOS does not know are skipped and reported once."""

    def __init__(self):
        self.keys = None
        self.keys_at = None
        self.supported = None
        self.missing = frozenset()
        self.sent = {}
        self.sent_at = None
        self.failed_at = None
        self.deferred = False
        self.refused = {}  # key -> clock of the refusal by EOS: it is retried after an interval
        self.unanswered = {}  # key -> clock of the last request without an answer: the others go first

    def due(self, sample, clock):
        refused_at = self.refused.get(sample.key)
        if refused_at is not None and clock - refused_at < SYNC_INTERVAL_S:
            return False
        previous = self.sent.get(sample.key)
        if previous is None:
            return True
        value, at = previous
        if clock - at >= SYNC_INTERVAL_S:
            return True
        return sample.key.endswith('-soc-factor') and abs(sample.value - value) >= SOC_STEP

    def sync(self, eos, samples, now, clock, calculating=False):
        """Return True after sending, False when EOS has no measurement API, None when idle or
        while a key EOS refused still waits for its retry.

        Errors propagate. EOS refusing a value holds back only that key for one interval; if
        EOS does not answer, the other keys are not asked and the next attempt waits one
        interval, so a failing EOS is not flooded every control cycle. While EOS reports a
        running calculation (``calculating``), a timeout only postpones the values: it is no
        failure, nothing is retried until the calculation ends, and then the values are sent
        at once. EOS takes them at the start of its next calculation, so the postponement
        changes no plan.
        """
        if getattr(eos, 'external', False) is True:
            return None  # Another tool feeds this EOS.
        if self.deferred:
            if calculating:
                return None
            self.deferred = False
        elif self.failed_at is not None and clock - self.failed_at < SYNC_INTERVAL_S:
            return None
        refusals = []
        try:
            result = self._sync(eos, samples, now, clock, refusals, CALCULATING_TIMEOUT_S if calculating else None)
        except Exception as error:
            if calculating and timed_out(error):
                self.deferred = True
                _LOGGER.debug('EOS measurements postponed while EOS calculates: exception=%s', type(error).__name__)
                return None
            self.failed_at = clock
            raise
        if refusals:
            raise refusals[0]  # EOS answers: only the refused keys wait.
        return result

    def _sync(self, eos, samples, now, clock, refusals, timeout=None):
        if self.keys_at is None or clock - self.keys_at >= KEYS_INTERVAL_S:
            keys = eos.measurement_keys() if timeout is None else eos.measurement_keys(timeout=timeout)
            self.keys_at = clock
            # Only a key set counts; None (or anything else) means EOS offers no measurement API.
            supported = isinstance(keys, (set, frozenset))
            if supported != self.supported and not supported:
                _LOGGER.info('EOS measurement API unavailable (eos_measurements_unsupported); SoC is not sent to EOS')
            self.supported, self.keys = supported, frozenset(keys) if supported else frozenset()
        self.failed_at = None
        if not self.supported:
            return False
        missing = frozenset(sample.key for sample in samples if sample.key not in self.keys)
        if missing != self.missing:
            if missing:
                # Keys are built from configured EOS resource ids, never from measured values.
                _LOGGER.info('EOS measurement keys not configured in EOS (eos_measurement_keys_missing): %s', ', '.join(sorted(missing)))
            self.missing = missing
        pending = [sample for sample in samples if sample.key in self.keys and self.due(sample, clock)]
        if not pending:
            return None
        # The first request without an answer ends the attempt. A key EOS never answers in time must not
        # keep the others from EOS with that, so it goes last next time.
        pending.sort(key=lambda sample: self.unanswered.get(sample.key, -inf))
        for sample in pending:
            try:
                if timeout is None:
                    eos.put_measurement(sample.key, sample.value, now)
                else:
                    eos.put_measurement(sample.key, sample.value, now, timeout=timeout)
            except (HTTPError, ValueError) as error:
                # EOS refused this value: it must not keep the others from EOS. No answer at all
                # (timeout, connection) ends the attempt for every key.
                self.refused[sample.key] = clock
                refusals.append(error)
            except Exception:
                self.unanswered[sample.key] = clock
                raise
            else:
                self.refused.pop(sample.key, None)
                self.sent[sample.key] = (sample.value, clock)
                self.sent_at = now
            self.unanswered.pop(sample.key, None)
        # A refused key that is not due yet keeps the notice of its refusal: nothing is done.
        return None if any(sample.key in self.refused and sample.key in self.keys for sample in samples) else True

    def diagnostics(self):
        """Which keys are sent, which EOS does not know; no values."""
        return {'supported': self.supported, 'keys': sorted(self.sent), 'missing': sorted(self.missing),
                'sent_at': self.sent_at.isoformat() if self.sent_at else None}
