"""撤销所有访问：未使用链接全部失效，并注销本应用的已登录设备会话。"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from lottery.access import revoke_all_access


class Command(BaseCommand):
    help = (
        "撤销所有访问：让所有未使用的一次性登录链接失效，"
        "并注销本应用已登录设备的会话（Django admin 会话保持不变）。"
    )

    def handle(self, *args, **options):
        revoked, logged_out = revoke_all_access()

        self.stdout.write(
            f"已撤销未使用的登录链接 {revoked} 条，"
            f"已注销已登录设备会话 {logged_out} 个。"
        )
