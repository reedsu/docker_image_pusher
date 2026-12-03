"""Shared exception identities for CLI execution and imported engines."""

class CommandError(Exception):
    def __init__(self, stage, code, tail):
        super().__init__(f"{stage}: exit {code}")
        self.stage, self.code, self.tail = stage, code, tail.lower()

class GlobalError(Exception):
    pass
