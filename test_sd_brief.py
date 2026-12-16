import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sd_note_delivery as sd
import sd_worker


class BriefTests(unittest.TestCase):
    def test_cli_updated_between_analysis_steps(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", LOCALAPPDATA=tmp), \
                patch.object(sd_worker.shutil, "which", return_value=None), \
                patch.object(sd_worker.subprocess, "run") as run:
            cli = Path(tmp) / "OpenAI/Codex/bin/new/codex.exe"
            cli.parent.mkdir(parents=True)
            cli.touch()
            output = Path(tmp) / "draft.md"
            output.write_text("ok", encoding="utf8")
            sd_worker.run_analysis(str(Path(tmp) / "gone.exe"), "test", output)
            self.assertEqual(run.call_args.args[0][0], str(cli))

    def test_queue_uses_type_not_service_flag(self):
        api = Mock()
        rows = [{"id": str(i), "group": {"name": "Demo"}, "created_time": {"value": 1},
                 "request_type": {"name": name}, "is_service_request": True}
                for i, name in enumerate(["Инцидент", " Запрос на  ОБСЛУЖИВАНИЕ ",
                                          "Запрос на изменение", "Другое", None, None], 1)]
        del rows[-1]["request_type"]
        api.get.side_effect = [{"list_info": {"has_more_rows": False}, "requests": rows},
                               {"request": {"id": "6", "request_type": {"name": "Запрос на изменение"}}}]
        found = sd_worker.candidates(api, 0, "Demo", group_field="name", closed=[])
        self.assertEqual([r["id"] for r in found], ["1", "2"])
        self.assertTrue(sd.is_release_task("Релиз (перенос доработок)"))
        self.assertFalse(sd.is_release_task("Сбой после обновления релиза"))

    def test_reclassified_before_analysis(self):
        card = {"request_type": {"name": "Запрос на изменение"}}
        with patch.object(sd_worker, "candidates", return_value=[{"id": "1"}]), \
                patch.object(sd_worker, "has_agent_note", return_value=False), \
                patch.object(sd_worker, "create_report") as analyze, \
                patch.object(sd_worker, "publish_note") as publish:
            sd_worker.poll(Mock(), 0, False, None,
                           {"export": Mock(return_value={"raw_request": {"request": card}})},
                           {"groups": ["Demo"], "closed": [], "author": "Agent"}, {})
            analyze.assert_not_called()
            publish.assert_not_called()

    def test_reclassified_before_post(self):
        api = Mock()
        api.get.side_effect = [{"notes": [], "list_info": {"has_more_rows": False}},
                               {"request": {"id": "1", "request_type": {"name": "Запрос на изменение"}}}]
        with tempfile.TemporaryDirectory() as tmp, patch.object(sd, "STATE_DIR", Path(tmp)), \
                patch.object(sd, "post_note") as post:
            result = sd.publish_note("1", "Что произошло — сбой.\n## Как исправить\n1. Проверить.",
                                     api, {}, {})
            self.assertEqual(result["status"], "skipped_type")
            post.assert_not_called()
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_json_diagnostics(self):
        brief = "Что произошло — ошибка JSON.\n## Что нужно для решения\n1. Проверить настройки."
        report = (brief + "\n## Подробный разбор\n"
                  "@json-check Настройки 001 Значение 150 Сервер,Путь\n"
                  "@json-check Настройки 002 Значение 0 -")
        visible, code = sd.split_report(sd_worker.prepare_report(report))
        self.assertEqual(visible, brief)
        self.assertEqual(code.count("ПрочитатьJSON(Читатель)"), 2)
        self.assertIn('УстановитьПараметр("Код", "001")', code)
        self.assertEqual(code.count("СтрДлина(СтрокаJSON) >= 150"), 1)
        self.assertEqual(code.count("СтрРазделить"), 1)
        for unsafe in ("@json-check", "ОписаниеОшибки", "Записать(", "HTTPСоединение",
                       "Сообщить(СтрокаJSON", "Сообщить(ЗначениеПоля"):
            self.assertNotIn(unsafe, code)
        for bad in ('001";Выполнить()', '001\n', 'Код=001', '1.2'):
            with self.assertRaises(ValueError):
                sd_worker.prepare_report(report.replace("001", bad))

    def test_repair_preserves_limits(self):
        report = "При записи возникла ошибка JSON.\n## Что нужно для решения\n1. Проверить настройку."
        self.assertEqual(sd_worker.prepare_report(report), "Что произошло — " + report)
        for invalid in ("# Фактура\n" + report, report + "а" * 600, report + "\n4. Лишнее"):
            with self.assertRaises(ValueError):
                sd_worker.prepare_report(invalid)

    def test_review_before_publication(self):
        brief = "Что произошло — сводка пришла рано.\n## Что нужно для решения\n1. Сверить расписание."
        def fake_exec(args, **kwargs):
            self.assertIn('model_reasoning_effort="high"', args)
            prompt = kwargs["input"].decode()
            self.assertIn("execute_query", prompt)
            self.assertIn("без исходных значений", prompt)
            self.assertIn("Не делай вывод по одному Неопределено", prompt)
            self.assertIn("При снятом признаке проверь Состав отдельно", prompt)
            self.assertIn("Не переспрашивай уже известное", prompt)
            self.assertIn("Различай названия обработок и связанных заданий", prompt)
            path = Path(args[args.index("--output-last-message") + 1])
            if path.name == "draft.md":
                self.assertIn("подтверждение его применения", prompt)
                path.write_text("Черновик проверки", encoding="utf-8")
            else:
                self.assertIn("в самом примечании", prompt)
                self.assertIn("Когда причина неизвестна", prompt)
                self.assertIn("Если их два, назови оба", prompt)
                self.assertIn("какое действие при каких условиях", prompt)
                self.assertIn("Не назначай точку отката", prompt)
                self.assertIn("Черновик проверки", kwargs["input"].decode())
                path.write_text(brief.removeprefix("Что произошло — "), encoding="utf-8")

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
        card = {"request": {"id": "1", "group": {"name": "Demo"}, "request_type": {"name": "Инцидент"}}}
        api.get.side_effect = [{"notes": [], "list_info": {"has_more_rows": False}},
                               card, {"note": note}, {"note": note}, card]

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
