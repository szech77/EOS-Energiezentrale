"""A charging current that follows a power budget, but not every change of the battery voltage."""

# A rise caused by the voltage alone is worth a command from this on (the larger one).
STEP_A = 2
STEP_SHARE = .05


class SteadyCurrent:
    def __init__(self):
        self.amps, self.budget_w = None, None

    def steady(self, amps, budget_w, maximum):
        """The current to command: lower values and larger budgets at once, else only by a step."""
        if (self.amps and budget_w <= self.budget_w and amps < maximum
                and 0 < amps - self.amps < max(STEP_A, amps * STEP_SHARE)):
            return self.amps
        self.amps, self.budget_w = amps, budget_w
        return amps
