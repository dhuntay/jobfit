import unittest

from jobfit.application_greenhouse_transport import reviewed_form, schema_hash

KEY = "greenhouse:test:123"
URL = "https://job-boards.greenhouse.io/test/jobs/123"


def control(ident, label, **extra):
    return {"id": ident, "label": label, "type": "text", "required": True, "visible": True, "disabled": False,
            **extra}


class HostedGreenhouseTests(unittest.TestCase):
    def test_reviewed_pick_and_optional_upload_are_mapped_without_inventing_unknowns(self):
        raw = {"fields": [control("email", "Email"), control("country", "Country*", role="combobox"),
                          control("unnamed-2", "unnamed-2", ariaHidden="true", tabIndex=-1),
                          control("candidate-location", "Location (City)*", role="combobox"),
                          control("resume", "Attach", type="file", required=False),
                          control("q-consent", "Agree to employer privacy policy")],
               "submitControls": [{"label": "Submit application", "disabled": False}], "multiStep": False}
        form = reviewed_form(KEY, URL, raw)
        self.assertEqual({row["id"]: row["key"] for row in form["fields"]},
                         {"email": "email", "country": "phone_country", "candidate-location": "location",
                          "resume": "resume", "q-consent": None})
        self.assertNotEqual(schema_hash(raw), schema_hash({**raw, "privacyLinks": ["New privacy terms"]}))
        with self.assertRaisesRegex(ValueError, "manual"):
            reviewed_form(KEY, URL, {**raw, "barrier": "CAPTCHA"})

    def test_changed_city_widget_requires_review(self):
        raw = {"fields": [control("email", "Email"), control("candidate-location", "Location (City)*")],
               "submitControls": [{"label": "Submit application", "disabled": False}], "multiStep": False}
        with self.assertRaisesRegex(ValueError, "city widget"):
            reviewed_form(KEY, URL, raw)
