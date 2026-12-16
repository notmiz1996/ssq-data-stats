"""测试辅助：通过真实的一次性登录入口建立已登录 client。"""

from lottery.access import generate_login_token


def login_test_client(client):
    """生成一条一次性链接，经过确认页并点击登录，返回本次使用的原始 token。"""
    raw_token, _record = generate_login_token()
    page = client.get(f"/enter/{raw_token}/")
    if page.status_code != 200 or "点击登录" not in page.content.decode("utf-8"):
        raise AssertionError(f"测试登录确认页异常：status={page.status_code}")
    response = client.post(f"/enter/{raw_token}/")
    if response.status_code != 302 or response.get("Location") != "/":
        raise AssertionError(
            f"测试登录失败：status={response.status_code}, "
            f"Location={response.get('Location')!r}"
        )
    return raw_token
