class ServiceError(Exception):
    pass


class ConflictError(ServiceError):
    pass


class InvalidChartError(ServiceError):
    pass


class ChartAlreadyRegisteredError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"A chart with the id '{chart_id}' is already registered.")
