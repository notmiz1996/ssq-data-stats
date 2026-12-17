"""数据库模型：双色球开奖记录与一次性登录链接。"""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

MIN_ISSUE = "2013001"
RED_COUNT = 6
RED_MIN = 1
RED_MAX = 33
BLUE_MIN = 1
BLUE_MAX = 16

ISSUE_PATTERN = re.compile(r"^[0-9]{7}$")


class Draw(models.Model):
    """一期双色球开奖。红球固定按升序保存为 red1..red6。"""

    issue = models.CharField("期号", max_length=7, unique=True)
    draw_date = models.DateField("开奖日期")
    red1 = models.PositiveSmallIntegerField("红球1")
    red2 = models.PositiveSmallIntegerField("红球2")
    red3 = models.PositiveSmallIntegerField("红球3")
    red4 = models.PositiveSmallIntegerField("红球4")
    red5 = models.PositiveSmallIntegerField("红球5")
    red6 = models.PositiveSmallIntegerField("红球6")
    blue = models.PositiveSmallIntegerField("蓝球")

    class Meta:
        ordering = ["-issue"]
        constraints = [
            models.CheckConstraint(
                condition=Q(red1__gte=RED_MIN, red1__lte=RED_MAX)
                & Q(red2__gte=RED_MIN, red2__lte=RED_MAX)
                & Q(red3__gte=RED_MIN, red3__lte=RED_MAX)
                & Q(red4__gte=RED_MIN, red4__lte=RED_MAX)
                & Q(red5__gte=RED_MIN, red5__lte=RED_MAX)
                & Q(red6__gte=RED_MIN, red6__lte=RED_MAX),
                name="lottery_draw_reds_in_range",
            ),
            models.CheckConstraint(
                condition=Q(red1__lt=F("red2"))
                & Q(red2__lt=F("red3"))
                & Q(red3__lt=F("red4"))
                & Q(red4__lt=F("red5"))
                & Q(red5__lt=F("red6")),
                name="lottery_draw_reds_strictly_ascending",
            ),
            models.CheckConstraint(
                condition=Q(blue__gte=BLUE_MIN, blue__lte=BLUE_MAX),
                name="lottery_draw_blue_in_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.issue} {self.draw_date} {self.red_display} + {self.blue_display}"

    @property
    def reds(self) -> list[int]:
        return [self.red1, self.red2, self.red3, self.red4, self.red5, self.red6]

    @property
    def red_set(self) -> frozenset[int]:
        return frozenset(self.reds)

    @property
    def red_display(self) -> str:
        return " ".join(f"{number:02d}" for number in self.reds)

    @property
    def blue_display(self) -> str:
        return f"{self.blue:02d}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        issue = (self.issue or "").strip()
        if not ISSUE_PATTERN.fullmatch(issue):
            errors["issue"] = "期号必须为 7 位数字，例如 2013001。"
        elif issue < MIN_ISSUE:
            errors["issue"] = f"期号不能早于 {MIN_ISSUE}。"

        values = [self.red1, self.red2, self.red3, self.red4, self.red5, self.red6]
        if any(value is None for value in values):
            errors["red1"] = "红球不能为空。"
        else:
            if any(not RED_MIN <= value <= RED_MAX for value in values):
                errors["red1"] = f"红球必须是 {RED_MIN}–{RED_MAX} 之间的整数。"
            if len(set(values)) != RED_COUNT:
                errors["red1"] = "红球必须为 6 个不重复的号码。"

        if self.blue is None or not BLUE_MIN <= self.blue <= BLUE_MAX:
            errors["blue"] = f"蓝球必须是 {BLUE_MIN}–{BLUE_MAX} 之间的整数。"

        if self.draw_date is None:
            errors["draw_date"] = "开奖日期不能为空。"

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        values = [self.red1, self.red2, self.red3, self.red4, self.red5, self.red6]
        if (
            all(isinstance(value, int) for value in values)
            and len(set(values)) == RED_COUNT
            and all(RED_MIN <= value <= RED_MAX for value in values)
        ):
            self.red1, self.red2, self.red3, self.red4, self.red5, self.red6 = sorted(
                values
            )
        self.full_clean()
        return super().save(*args, **kwargs)


class LoginToken(models.Model):
    """一次性登录链接。

    原始 token 只在生成命令输出中出现一次；数据库只保存其 SHA-256 哈希。
    消费使用带条件的原子 UPDATE，确保同一链接在并发下也只能成功一次。
    """

    token_hash = models.CharField("token 哈希", max_length=64, unique=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    expires_at = models.DateTimeField("过期时间")
    used_at = models.DateTimeField("使用时间", null=True, blank=True)
    revoked_at = models.DateTimeField("撤销时间", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "登录链接"
        verbose_name_plural = "登录链接"

    def __str__(self) -> str:
        return f"登录链接 #{self.pk}（{self.created_at:%Y-%m-%d %H:%M}）"
