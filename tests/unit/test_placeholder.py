import src


def test_package_importable() -> None:
    assert src.__name__ == "src"
