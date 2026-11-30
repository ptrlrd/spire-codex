from uvicorn.config import Config


def test_uvicorn_picks_the_compiled_loop_and_parser():
    config = Config("app.main:app")
    config.load()
    assert config.http_protocol_class.__module__.endswith("httptools_impl")
    assert config.get_loop_factory().__module__.startswith("uvloop")
