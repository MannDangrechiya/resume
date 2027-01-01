import unittest
from unittest.mock import patch

from discovery_providers import build_expansion_providers
from remoteok_provider import RemoteOKProvider
from remotive_provider import RemotiveProvider


class TestRemoteProviders(unittest.TestCase):
    def test_remotive_parse_response(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": 101,
                    "url": "https://remotive.com/remote-jobs/software-dev/flutter-dev-101",
                    "title": "Flutter Developer",
                    "company_name": "RemoteCo",
                    "job_type": "full_time",
                    "publication_date": "2026-12-28T10:00:00",
                    "candidate_required_location": "Worldwide",
                    "salary": "$60k",
                    "description": "<p>Build <b>Flutter</b> apps.</p>",
                    "tags": ["flutter", "dart"],
                    "category": "Software Development",
                }
            ]
        }
        vacs = RemotiveProvider.parse_response(payload)
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].company, "RemoteCo")
        self.assertEqual(vacs[0].title, "Flutter Developer")
        self.assertEqual(vacs[0].source, "remotive")
        self.assertEqual(vacs[0].workplace_type, "remote")
        self.assertIn("Build Flutter apps.", vacs[0].description)

    def test_remoteok_parse_response_filters_keywords(self) -> None:
        payload = [
            {"legal": "RemoteOK API"},
            {
                "id": "202",
                "position": "Senior Flutter Engineer",
                "company": "AppStudio",
                "url": "https://remoteok.com/remote-jobs/202",
                "apply_url": "https://jobs.lever.co/appstudio/202",
                "location": "Remote",
                "salary_min": 50000,
                "salary_max": 80000,
                "tags": ["flutter", "mobile"],
                "description": "<p>Dart and Firebase</p>",
                "date": "2026-12-28T09:00:00+00:00",
            },
            {
                "id": "203",
                "position": "Payroll Accountant",
                "company": "FinanceInc",
                "url": "https://remoteok.com/remote-jobs/203",
                "tags": ["accounting"],
                "description": "<p>General ledger</p>",
            },
        ]
        vacs = RemoteOKProvider.parse_response(payload)
        self.assertEqual(len(vacs), 1)
        self.assertEqual(vacs[0].company, "AppStudio")
        self.assertEqual(vacs[0].ats_provider, "lever")
        self.assertEqual(vacs[0].salary_text, "$50,000 - $80,000")

    def test_build_expansion_providers_includes_remotive_and_remoteok_when_enabled(self) -> None:
        with patch.dict(
            "os.environ",
            {"ENABLE_REMOTIVE_DISCOVERY": "true", "ENABLE_REMOTEOK_DISCOVERY": "true"},
            clear=False,
        ):
            provs = build_expansion_providers()
            names = [p.name for p in provs]
            self.assertIn("remotive", names)
            self.assertIn("remoteok", names)


if __name__ == "__main__":
    unittest.main()
