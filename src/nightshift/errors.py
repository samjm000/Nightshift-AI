class NightShiftError(Exception):
    def __init__(self, message: str, kind: str = "execution"):
        super().__init__(message)
        self.kind = kind

    @property
    def blocks(self) -> bool:
        return self.kind in {"authentication", "rate_limit", "transient", "permission",
                             "configuration", "dependency", "inference"}
