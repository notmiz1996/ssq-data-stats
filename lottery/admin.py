from django.contrib import admin

from .models import Draw


@admin.register(Draw)
class DrawAdmin(admin.ModelAdmin):
    list_display = (
        "issue",
        "draw_date",
        "red1",
        "red2",
        "red3",
        "red4",
        "red5",
        "red6",
        "blue",
    )
    list_filter = ("draw_date",)
    search_fields = ("issue",)
    ordering = ("-issue",)
    list_per_page = 50
