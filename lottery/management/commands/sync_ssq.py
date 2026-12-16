"""管理命令：手动从官方接口同步双色球开奖数据。"""

from django.core.management.base import BaseCommand, CommandError

from lottery.services import SyncError, sync_draws


class Command(BaseCommand):
    help = "从官方接口同步双色球开奖数据（2013001 至今，默认增量，可加 --full 全量校对）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--full",
            action="store_true",
            help="从 2013001 起全量重新拉取并按期号幂等更新",
        )

    def handle(self, *args, **options):
        try:
            report = sync_draws(full=options["full"])
        except SyncError as exc:
            raise CommandError(f"同步失败，已保留本地已有数据：{exc}") from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"同步完成（{report.mode_label}，起始期号 {report.start_issue}）："
                f"获取 {report.fetched} 期，新增 {report.created} 期，"
                f"更新 {report.updated} 期，未变化 {report.unchanged} 期，"
                f"本地共 {report.stored} 期，最新 {report.latest_issue or '—'}。"
            )
        )
