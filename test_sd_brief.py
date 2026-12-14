import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sd_note_delivery as sd
import sd_worker


class BriefTests(unittest.TestCase):
    def test_review_before_publication(self):
        brief = "Что произошло — сводка пришла рано.\n## Что нужно для решения\n1. Сверить расписание."
        def fake_exec(args, **kwargs):
            self.assertIn('model_reasoning_effort="high"', args)
            prompt = kwargs["input"].decode()
            self.assertIn("Не переспрашивай уже известное", prompt)
            self.assertIn("Различай названия обработок и связанных заданий", prompt)
            path = Path(args[args.index("--output-last-message") + 1])
            if path.name == "draft.md":
                path.write_text("Черновик проверки", encoding="utf-8")
            else:
                self.assertIn("Если их два, назови оба", prompt)
                self.assertIn("какое действие при каких условиях", prompt)
                self.assertIn("Не назначай точку отката", prompt)
                self.assertIn("Черновик проверки", kwargs["input"].decode())
                path.write_text(brief, encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp, patch.object(sd_worker.subprocess, "run", side_effect=fake_exec) as run:
            target = Path(tmp) / "final.md"
            sd_worker.create_report("1", target, "codex", {})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), brief)

    def test_zup_example_in_note(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        example = next(block for block in guide.split("\n\n") if block.startswith("Что произошло — в ЗУП"))
        brief, _ = sd.split_report(example)
        visible = sd.note_text(sd.render_note("SD-10002", brief))
        for phrase in ("две обработки", "«Уведомление об отпуске»", "«Напоминание об отпуске»",
                       "В обеих базах", "с 06:00 на 08:00"):
            self.assertIn(phrase, visible)
        self.assertRegex(visible, r"в ЗУП \w+ и ЗУП \w+")
        self.assertNotIn("?", visible)

    def test_contract_example_in_note(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        example = next(block for block in guide.split("\n\n") if block.startswith("Что произошло — в УПП"))
        brief, _ = sd.split_report(example)
        visible = sd.note_text(sd.render_note("SD-10001", brief))
        for phrase in ("при повторной записи подписанного договора", "к активному допсоглашению",
                       "должна остаться открытой", "только подтверждённые переходы"):
            self.assertIn(phrase, visible)

    def test_solution(self):
        brief = "Что произошло — задание отключено.\n## Как исправить\n1. Включить задание.\n2. Проверить запуск."
        self.assertEqual(sd.split_report(brief), (brief, ""))

    def test_no_long_fallback(self):
        brief = "Что произошло — сбой.\n## Как исправить\n1. Проверить журнал."
        for report in ("## Фактура\nТекст", brief + "а" * 600,
                       brief + "\n## Ответ пользователю", brief + "\n2. Два\n3. Три\n4. Четыре"):
            with self.assertRaises(ValueError):
                sd.publish_note("1", report, None, None, {})

    def test_details_only_attached(self):
        brief = ("Что произошло — сводка пришла в 06:00 вместо 08:00.\n"
                 "## Что нужно для решения\n1. Определить задание по журналу регистрации.")
        api = Mock()
        note = {"id": "7", **sd.NOTE_FLAGS}
        api.get.side_effect = [{"notes": [], "list_info": {"has_more_rows": False}},
                               {"request": {"id": "1", "group": {"name": "Demo"}}},
                               {"note": note}, {"note": note}]

        def post(client, config, path, description):
            note["description"] = description
            return {"note": note}

        with tempfile.TemporaryDirectory() as tmp, patch.object(sd, "STATE_DIR", Path(tmp)), \
                patch.object(sd, "post_note", side_effect=post), \
                patch.object(sd, "deliver_file", return_value={"status": "sent"}) as upload:
            result = sd.publish_note("1", brief + "\n\n## Подробный разбор\nФактура", api, {}, {"notes_api_key": "test"}, allowed_group_names=["Demo"])
            self.assertEqual(result["status"], "sent")
            self.assertIn("Что нужно для решения", note["description"])
            self.assertNotIn("Фактура", note["description"])
            self.assertEqual(upload.call_args.args[2:4], ("analysis.md", "Фактура".encode()))
