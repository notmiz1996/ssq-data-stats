"""撤销所有访问：未使用链接全部失效，并注销本应用的已登录设备会话。"""

from __future__ import annotations

from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand
from django.utils import timezone

from lottery.access import SESSION_KEY
from lottery.models import LoginToken


class Command(BaseCommand):
    help = (
        "撤销所有访问：让所有未使用的一次性登录链接失效，"
        "并注销本应用已登录设备的会话（Django admin 会话保持不变）。"
    )

    def handle(self, *args, **options):
        now = timezone.now()
        revoked = LoginToken.objects.filter(
            used_at__isnull=True, revoked_at__isnull=True
        ).update(revoked_at=now)

        lottery_session_keys: list[str] = []
        for session in Session.objects.all().iterator():
            try:
                data = session.get_decoded()
            except Exception:
                # 损坏或无法解码的会话不参与撤销，避免误删其他系统会话。
                continue
            if data.get(SESSION_KEY):
                lottery_session_keys.append(session.session_key)
        if lottery_session_keys:
            Session.objects.filter(session_key__in=lottery_session_keys).delete()

        self.stdout.write(
            f"已撤销未使用的登录链接 {revoked} 条，"
            f"已注销已登录设备会话 {len(lottery_session_keys)} 个。"
        )
