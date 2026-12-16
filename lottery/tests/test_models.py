from datetime import date

from django.core.exceptions import ValidationError
from django.test import TestCase

from lottery.models import Draw


def draw_values(**overrides):
    values = {
        "issue": "2024001",
        "draw_date": date(2024, 1, 2),
        "red1": 1,
        "red2": 2,
        "red3": 3,
        "red4": 4,
        "red5": 5,
        "red6": 6,
        "blue": 8,
    }
    values.update(overrides)
    return values


class DrawModelTests(TestCase):
    def test_create_sorts_reds_and_exposes_display_helpers(self):
        draw = Draw.objects.create(
            **draw_values(red1=33, red2=1, red3=14, red4=5, red5=8, red6=2)
        )
        draw.refresh_from_db()
        self.assertEqual(draw.reds, [1, 2, 5, 8, 14, 33])
        self.assertEqual(draw.red_display, "01 02 05 08 14 33")
        self.assertEqual(draw.blue_display, "08")
        self.assertEqual(str(draw), "2024001 2024-01-02 01 02 05 08 14 33 + 08")

    def test_red_duplicates_are_rejected(self):
        with self.assertRaises(ValidationError):
            Draw.objects.create(**draw_values(red1=1, red2=1, red3=2, red4=3, red5=4, red6=5))

    def test_red_out_of_range_is_rejected(self):
        for reds in ((0, 1, 2, 3, 4, 5), (28, 29, 30, 31, 32, 34)):
            with self.subTest(reds=reds), self.assertRaises(ValidationError):
                Draw.objects.create(
                    **draw_values(
                        red1=reds[0],
                        red2=reds[1],
                        red3=reds[2],
                        red4=reds[3],
                        red5=reds[4],
                        red6=reds[5],
                    )
                )

    def test_blue_out_of_range_is_rejected(self):
        for blue in (0, 17):
            with self.subTest(blue=blue), self.assertRaises(ValidationError):
                Draw.objects.create(**draw_values(blue=blue))

    def test_issue_must_be_seven_digits_from_2013001_on(self):
        for issue in ("abc", "2024", "2013000", "2012001", "20240011"):
            with self.subTest(issue=issue), self.assertRaises(ValidationError):
                Draw.objects.create(**draw_values(issue=issue))

    def test_earliest_official_issue_2013001_is_accepted(self):
        draw = Draw.objects.create(**draw_values(issue="2013001"))
        self.assertEqual(draw.issue, "2013001")

    def test_issue_is_unique(self):
        Draw.objects.create(**draw_values())
        with self.assertRaises(ValidationError):
            Draw.objects.create(**draw_values(draw_date=date(2024, 1, 4)))

    def test_draw_date_is_required(self):
        with self.assertRaises(ValidationError):
            Draw.objects.create(**draw_values(draw_date=None))
