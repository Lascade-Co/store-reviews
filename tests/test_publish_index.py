import unittest
from unittest.mock import patch

import publish_index


APPS = [
    {"appcode": "kayak", "appname": "Kayak"},
    {"appcode": "hotels", "appname": "Hotels.com"},
    {"appcode": "sky", "appname": "Skyscanner"},
]


def summary(run_id: str, new: int, auto: int, appname: str) -> dict:
    return {"run_id": run_id, "new": new, "auto": auto, "appname": appname}


class AggregateRunTests(unittest.TestCase):
    def test_sums_only_this_runs_summaries(self):
        files = {
            "kayak": summary("R1", 4, 3, "Kayak"),
            "hotels": summary("R1", 3, 2, "Hotels.com"),
            "sky": summary("R1", 0, 0, "Skyscanner"),  # ran, but no new reviews
        }
        with patch.object(
            publish_index.publish, "download_run_summary", side_effect=lambda code: files.get(code)
        ):
            total_new, total_auto, apps_with_new = publish_index._aggregate_run(APPS, "R1")

        self.assertEqual(total_new, 7)
        self.assertEqual(total_auto, 5)
        # Only apps that actually got new reviews are listed; the 0-new app is not.
        self.assertEqual(apps_with_new, ["Kayak", "Hotels.com"])

    def test_ignores_stale_run_and_missing_files(self):
        files = {
            "kayak": summary("R2", 5, 1, "Kayak"),  # this run
            "hotels": summary("R1", 9, 9, "Hotels.com"),  # stale (job failed this run)
            # "sky" has no file at all (never ran)
        }
        with patch.object(
            publish_index.publish, "download_run_summary", side_effect=lambda code: files.get(code)
        ):
            total_new, total_auto, apps_with_new = publish_index._aggregate_run(APPS, "R2")

        self.assertEqual(total_new, 5)  # stale 9 excluded
        self.assertEqual(total_auto, 1)
        self.assertEqual(apps_with_new, ["Kayak"])

    def test_empty_run_id_fails_closed(self):
        # No run id → can't separate this run's summaries from stale ones, so sum
        # nothing (no Slack) instead of counting every leftover.
        with patch.object(publish_index.publish, "download_run_summary") as dl:
            result = publish_index._aggregate_run(APPS, "")
        self.assertEqual(result, (0, 0, []))
        dl.assert_not_called()


class MainNotifiesOnceTests(unittest.TestCase):
    def test_main_posts_one_combined_message(self):
        files = {
            "kayak": summary("R9", 2, 2, "Kayak"),
            "hotels": summary("R9", 1, 0, "Hotels.com"),
            "sky": summary("R9", 0, 0, "Skyscanner"),
        }
        with patch.object(publish_index, "_load_apps", return_value=APPS), patch.object(
            publish_index, "rebuild_index_atomically"
        ), patch.object(
            publish_index.publish, "download_run_summary", side_effect=lambda code: files.get(code)
        ), patch.object(
            publish_index.publish, "notify_slack"
        ) as notify, patch.dict(
            "os.environ", {"GITHUB_RUN_ID": "R9"}
        ):
            publish_index.main()

        notify.assert_called_once_with(3, 2, ["Kayak", "Hotels.com"])


if __name__ == "__main__":
    unittest.main()
