"""The rate limiter and the metrics collector each work out which route a
request belongs to by matching it against every route, on every request,
before the router does the same. Both answers depend only on the method,
the path and the route table, so they are remembered here."""

_MAX_ENTRIES = 8192


def _shape(scope, routes) -> tuple:
    return (
        len(routes),
        scope.get("type"),
        scope.get("method"),
        scope.get("path"),
        scope.get("root_path"),
    )


def _store(table: dict, key, value):
    if len(table) >= _MAX_ENTRIES:
        table.clear()
    table[key] = value
    return value


def remember_handler(find):
    """slowapi's _find_route_handler(routes, scope)."""
    table: dict = {}

    def find_route_handler(routes, scope):
        key = _shape(scope, routes)
        if key in table:
            return table[key]
        return _store(table, key, find(routes, scope))

    find_route_handler.table = table
    find_route_handler.direct = find
    return find_route_handler


def remember_route_name(find):
    """The metrics collector's get_route_name(request, include_root_path)."""
    table: dict = {}

    def get_route_name(request, should_include_root_path):
        scope = request.scope
        routes = getattr(scope.get("app"), "routes", None)
        if not routes:
            return find(request, should_include_root_path)
        key = (_shape(scope, routes), bool(should_include_root_path))
        if key in table:
            return table[key]
        return _store(table, key, find(request, should_include_root_path))

    get_route_name.table = table
    get_route_name.direct = find
    return get_route_name


def install() -> None:
    import slowapi.middleware as limiter_middleware
    from prometheus_fastapi_instrumentator import routing as metrics_routing

    if not hasattr(limiter_middleware._find_route_handler, "direct"):
        limiter_middleware._find_route_handler = remember_handler(
            limiter_middleware._find_route_handler
        )
    if not hasattr(metrics_routing.get_route_name, "direct"):
        metrics_routing.get_route_name = remember_route_name(
            metrics_routing.get_route_name
        )
