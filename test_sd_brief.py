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
            run.return_value.stdout = b"[]"
            sd_worker.run_analysis(str(Path(tmp) / "gone.exe"), "test", output)
            self.assertEqual(run.call_args.args[0][0], str(cli))
            self.assertEqual(run.call_args_list[0].args[0][0], str(cli))

    def test_no_analysis_when_desktop_available_or_check_fails(self):
        for data, error in ((b'[{"name":"cua_repl","enabled":true}]', RuntimeError),
                            (b'[{"name":"unified-computer-use"}]', RuntimeError),
                            (b"invalid", ValueError), (b"{}", ValueError)):
            with self.subTest(data=data), patch.object(sd_worker.subprocess, "run") as run:
                run.return_value.stdout = data
                with self.assertRaises(error):
                    sd_worker.run_analysis("codex", "test", Path("draft.md"))
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][-3:], ["mcp", "list", "--json"])
                self.assertNotIn("input", run.call_args.kwargs)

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
            sd_worker.process_ticket(sd_worker.Job("1"), Mock(), 0, None,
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
        brief = ("Что произошло — Недостаточно данных для решения. Ошибка JSON.\n"
                 "## Что нужно для решения\n1. Проверить настройки.")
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
        self.assertEqual(sd_worker.prepare_report(report), "Что произошло — " + sd.MISSING_DATA + " " + report)
        for invalid in ("# Фактура\n" + report, report + "а" * 600, report + "\n4. Лишнее"):
            with self.assertRaises(ValueError):
                sd_worker.prepare_report(invalid)

    def test_assessment_visible_once_below_ticket_marker(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        colors = {"## Как исправить": ("🟢", "#DCFCE7"),
                  "## Как проверить гипотезу": ("🟡", "#FEF3C7"),
                  "## Что нужно для решения": ("🔴", "#FEE2E2")}
        for heading, label in sd.ASSESSMENTS.items():
            with self.subTest(heading=heading):
                example = next(p for p in guide.split("\n\n")
                               if p.startswith("Что произошло —") and heading in p.splitlines())
                brief, _ = sd.outgoing_report(sd_worker.prepare_report(example))
                markup = sd.render_note("SD-1", sd.assessed_brief(brief))
                icon, background = colors[heading]
                self.assertIn(f"background-color: {background}", markup)
                self.assertIn(f"<strong>{icon} Оценка ИИ — {label}</strong>", markup)
                text = sd.note_text(markup)
                self.assertEqual(text, sd.note_text(markup.replace(icon + " ", "")))
                self.assertTrue(sd.has_marker({"description": markup}, "SD-1"))
                self.assertEqual(text.count(label), 1)
                self.assertLess(text.index("Оценка ИИ — " + label), text.index("Что произошло"))
                self.assertIn(heading[3:], text)

    def test_only_exact_assessment_lines_get_color(self):
        label = sd.ASSESSMENT_PREFIX + sd.MISSING_DATA
        markup = sd.render_note("SD-1", f"Цитата — {label}\n{label} <script>\n```\n{label}\n```")
        self.assertNotIn("background-color", markup)
        self.assertNotIn("🔴", markup)
        self.assertIn("&lt;script&gt;", markup)

    def test_hypothesis_requires_observation_and_check(self):
        brief = ("Что произошло — Отказ в журнале. Гипотеза — неверный формат.\n"
                 "## Как проверить гипотезу\n1. Сверить формат сообщения со схемой.")
        self.assertEqual(sd_worker.prepare_report(brief), brief)
        for invalid in (brief.replace("Отказ в журнале. ", ""),
                        brief.replace("Сверить", "Изменить"),
                        brief.replace(sd.HYPOTHESIS, "## Как исправить")):
            with self.subTest(invalid=invalid), self.assertRaises(sd.UnverifiedAdvice):
                sd.publish_note("1", invalid, None, None, {})

    def test_unknown_solution_examples(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        examples = [part for part in guide.split("\n\n")
                    if part.startswith("Что произошло — Недостаточно данных для решения.")]
        for fact in ("расшифровку начислений", "текущий фильтр дат"):
            with self.subTest(fact=fact):
                example = next(part for part in examples if fact in part)
                self.assertEqual(sd_worker.prepare_report(example), example)
                self.assertIn("## Что нужно для решения", example)
                self.assertNotIn("## Как исправить", example)

    def test_missing_data_warning_preserves_history_and_length_limit(self):
        old = "Что произошло — Сумма не меняется.\n## Что нужно для решения\n1. Сверить период."
        self.assertEqual(sd.split_report(old), (old, ""))
        brief = sd_worker.prepare_report(old)
        self.assertEqual(sd.outgoing_report(brief), (brief, ""))
        self.assertEqual(brief.count(sd.MISSING_DATA), 1)
        exact = old + "а" * (600 - len(brief))
        self.assertEqual(len(sd_worker.prepare_report(exact)), 600)
        with self.assertRaises(sd.UnverifiedAdvice):
            sd_worker.prepare_report(exact + "а")

    def test_no_speculative_publication(self):
        for brief in ("Что произошло — Сбой.\n## Что нужно для решения\n1. Вероятно, выбран другой вид.",
                      "Что произошло — Скорее всего, сбой загрузки.\n## Как исправить\n1. Повторить.",
                      "Что произошло — Недостаточно данных для решения.\n## Как исправить\n1. Повторить."):
            with self.subTest(brief=brief), self.assertRaises(sd.UnverifiedAdvice):
                sd.publish_note("1", brief, None, None, {})

    def test_review_before_publication(self):
        brief = ("Что произошло — Недостаточно данных для решения. Сводка пришла рано.\n"
                 "## Что нужно для решения\n1. Сверить расписание.")
        def fake_exec(args, **kwargs):
            disabled = {args[i+1] for i, flag in enumerate(args) if flag == "--disable"}
            self.assertTrue({"computer_use", "plugins", "browser_use", "browser_use_external",
                             "in_app_browser", "browser_use_full_cdp_access"} <= disabled)
            if "mcp" in args:
                return Mock(stdout=b'[{"name":"1c","enabled":true},{"name":"cua_repl","enabled":false}]')
            self.assertIn('model_reasoning_effort="high"', args)
            prompt = kwargs["input"].decode()
            self.assertIn("Запрещены Computer Use", prompt)
            self.assertIn("OCR TEST 123", prompt)
            self.assertNotIn("image_token", prompt)
            self.assertIn("execute_query", prompt)
            self.assertIn("без исходных значений", prompt)
            self.assertIn("Не делай вывод по одному Неопределено", prompt)
            self.assertIn("сравни ссылки на объект", prompt)
            self.assertIn("Если номер исходного документа не указан", prompt)
            self.assertIn("Совпадение артикула", prompt)
            self.assertIn("При снятом признаке проверь Состав отдельно", prompt)
            self.assertIn("Не переспрашивай уже известное", prompt)
            self.assertIn(sd.MISSING_DATA, prompt)
            self.assertNotIn("вероятный объект", prompt)
            self.assertIn("Различай названия обработок и связанных заданий", prompt)
            path = Path(args[args.index("--output-last-message") + 1])
            if path.name == "draft.md":
                self.assertIn("подтверждение его применения", prompt)
                path.write_text("Черновик проверки", encoding="utf-8")
            else:
                self.assertIn("в самом примечании", prompt)
                self.assertIn("Когда причина неизвестна", prompt)
                self.assertIn("Если их два, назови оба", prompt)
                self.assertIn("покажи в примечании обе стороны с кодами", prompt)
                self.assertIn("какое действие при каких условиях", prompt)
                self.assertIn("Не назначай точку отката", prompt)
                self.assertIn("назови вид документа и точные поля", prompt)
                self.assertIn("Одного действия достаточно", prompt)
                self.assertIn("Черновик проверки", kwargs["input"].decode())
                path.write_text(brief.removeprefix("Что произошло — "), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp, patch.object(sd_worker.subprocess, "run", side_effect=fake_exec) as run:
            target = Path(tmp) / "final.md"
            sd_worker.create_report("1", target, "codex", {
                "events": [{"detail": {"notification": {"image_token": "test"}}}],
                "screenshot_ocr": {"items": [{"text": "OCR TEST 123"}]}})
            self.assertEqual(["exec" in call.args[0] for call in run.call_args_list],
                             [False, True, False, True])
            self.assertEqual(target.read_text(encoding="utf-8"), brief)

    def test_note_identifies_both_items_before_recommending_replacement(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        example = next(block for block in guide.split("\n\n") if block.startswith("Что произошло — в строке 2"))
        brief, _ = sd.split_report(sd_worker.prepare_report(example))
        visible = sd.note_text(sd.render_note("SD-10001", brief))
        self.assertIn("выбрана позиция Н-02", visible)
        self.assertIn("цена установлена для Н-01", visible)
        self.assertIn("По спецификации клиента нужна Н-01", visible)

    def test_delivery_example_has_one_concrete_action(self):
        guide = (sd.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        example = next(block for block in guide.split("\n\n")
                       if block.startswith("Что произошло — адрес и контакт"))
        brief, _ = sd.split_report(sd_worker.prepare_report(example))
        summary, _, action = brief.splitlines()
        self.assertIn("уже доступно для выбора", summary)
        for field in ("УПП", "Реализация товаров и услуг", "Адрес доставки", "Контакт получателя"):
            self.assertIn(field, action)
        self.assertNotIn("остальные поля", brief)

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
        card = {"request": {"id": "1", "group": {"name": "Demo"}, "status": {"id": "1"},
                            "request_type": {"name": "Инцидент"}}}
        api.get.side_effect = [{"notes": [], "list_info": {"has_more_rows": False}},
                               card, {"note": note}, {"note": note}, card]

        def post(client, config, path, description):
            note["description"] = description
            return {"note": note}

        with tempfile.TemporaryDirectory() as tmp, patch.object(sd, "STATE_DIR", Path(tmp)), \
                patch.object(sd, "post_note", side_effect=post), \
                patch.object(sd, "deliver_file", return_value={"status": "sent"}) as upload:
            result = sd.publish_note("1", brief + "\n\n## Подробный разбор\nФактура", api, {},
                                     {"notes_api_key": "test", "closed": ["9"]}, allowed_group_names=["Demo"])
            self.assertEqual(result["status"], "sent")
            self.assertIn("Что нужно для решения", note["description"])
            self.assertIn("🔴 Оценка ИИ", note["description"])
            self.assertIn("Оценка ИИ — " + sd.MISSING_DATA, note["description"])
            self.assertEqual(note["description"].count(sd.MISSING_DATA), 1)
            self.assertNotIn("Фактура", note["description"])
            self.assertEqual(upload.call_args.args[2:4], ("analysis.md", "Фактура".encode()))


class FreshnessTests(unittest.TestCase):
    config = {"groups": ["Demo"], "closed": ["9"], "author": "Agent"}
    brief = "Что произошло — выбор восстановлен.\n## Как исправить\n1. Проверить адрес."

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start_patch(patch.object(sd_worker, "ROOT", self.root))
        self.start_patch(patch.object(sd_worker, "STATE_DIR", self.root))
        self.start_patch(patch.object(sd, "STATE_DIR", self.root))
        self.start_patch(patch.object(sd_worker, "candidates", return_value=[{"id": "1"}]))
        self.notes = self.start_patch(patch.object(sd_worker, "has_agent_note", return_value=False))
        self.ocr = self.start_patch(patch.object(sd_worker, "collect_images", return_value={}))
        self.run = self.start_patch(patch.object(sd_worker, "run_analysis", return_value=self.brief))
        self.post = self.start_patch(patch.object(sd, "post_note"))
        self.publish = self.start_patch(patch.object(sd_worker, "publish_note", return_value={"status": "sent"}))

    def test_uncertain_delivery_requires_reconciliation(self):
        (self.root / "1.json").write_text('{"status":"pending_confirmation"}', encoding="utf8")
        self.poll()
        self.run.assert_not_called()
        self.publish.assert_not_called()

    def card(self, *messages, **changes):
        request = {"id": "1", "group": {"name": "Demo"}, "status": {"id": "1"},
                   "request_type": {"name": "Инцидент"}, **changes}
        return {"raw_request": {"request": request}, "errors": [],
                "coverage": {"conversation_pages": "complete", "details": "complete"},
                "events": [{"detail": {"notification": {"description": msg}}} for msg in messages]}

    def poll(self, *versions):
        export = Mock(side_effect=versions)
        api = Mock()
        jobs, complete = sd_worker.scan(api, 0, self.config)
        self.assertTrue(complete)
        for job in jobs:
            sd_worker.process_ticket(job, api, 0, "codex", {"export": export}, self.config, {})

    def test_latest_solution_and_reply_reach_final_review(self):
        old = self.root / "SD-1 — Разбор и решение.md"
        old.write_text("Устаревший текст", encoding="utf8")
        changed = self.card("Список пуст", resolution={"content": "Соглашение создано"})
        latest = self.card("Список пуст", "Теперь есть", resolution={"content": "Соглашение создано"})
        self.run.side_effect = ["Черновик", "Устаревший вывод", self.brief]
        self.poll(self.card(), changed, latest, latest)
        draft, review, retry = [c.args[1] for c in self.run.call_args_list]
        self.assertIn("сохранился бы сбой без одноимённой записи", draft)
        self.assertIn("Соглашение создано", review)
        self.assertNotIn("Теперь есть", review)
        self.assertIn("Теперь есть", retry)
        self.assertIn("исправь и примечание, и подробности", retry)
        self.assertEqual(self.ocr.call_count, 3)
        self.publish.assert_called_once()
        self.assertEqual(self.publish.call_args.args[1], self.brief)
        self.assertEqual(old.read_text(encoding="utf8"), "Устаревший текст")

    def test_chronology_preserves_event_indexes_and_missing_times(self):
        card = self.card(resolution={"content": "Готово", "submitted_on": {"value": "20"}})
        card["events"] = [
            {"detail": {"notification": {"sent_time": {"value": "30"}}}},
            {"detail": {"note": {"added_time": {"value": "10"}, "last_updated_time": {"value": "40"}}}},
            {"summary": {"performed_time": {"value": "-1"}}},
            {"timestamp": {"epoch_ms": 20}}]
        rows = sd_worker.chronology(card)
        self.assertEqual([r["ms"] for r in rows], [10, 20, 20, 30, None])
        self.assertEqual([r.get("event_index") for r in rows], [1, None, 3, 0, 2])
        self.assertEqual(rows[0]["edited_ms"], 40)
        self.assertEqual(rows[1]["kind"], "resolution")
        self.assertIn("notification", card["events"][0]["detail"])

    def test_updated_timeline_and_case_rules_reach_both_stages(self):
        initial = self.card("Список пуст")
        latest = self.card("Список пуст", "Появился вариант")
        latest["events"][1]["summary"] = {"sent_time": {"value": "30"}}
        self.poll(initial, latest, latest)
        draft, review = [c.args[1] for c in self.run.call_args_list]
        for prompt in (draft, review):
            self.assertIn('"read_at_ms":', prompt)
            self.assertIn('"chronology":', prompt)
            for rule in ("согласовать удобное время", "без повторного импорта",
                         "историю текущего", "Исключи повторное списание",
                         "ручной выбор, автоподбор и заполнение документа"):
                self.assertIn(rule, prompt)
        self.assertNotIn('"ms": 30', draft)
        self.assertIn('"ms": 30', review)

    def test_speculation_rechecked_before_sending(self):
        guess = ("Что произошло — Доплаты нет.\n## Что нужно для решения\n"
                 "1. Вероятно, применяется начисление из другого документа.")
        fixed = ("Что произошло — Доплаты нет, документ недоступен.\n## Что нужно для решения\n"
                 "1. Сохранить расшифровку расчёта до правок.")
        self.run.side_effect = ["Черновик", guess, fixed]
        self.poll(*(self.card() for _ in range(4)))
        self.assertIn("Перепиши примечание без догадок", self.run.call_args.args[1])
        self.publish.assert_called_once()
        brief = self.publish.call_args.args[1]
        self.assertIn(sd.MISSING_DATA, brief)
        self.assertNotIn("Вероятно", brief)

    def test_repeated_speculation_stops_delivery(self):
        guess = "Что произошло — Вероятно, сбой.\n## Как исправить\n1. Повторить."
        self.run.side_effect = ["Черновик", guess, guess]
        with self.assertRaises(sd.UnverifiedAdvice):
            self.poll(*(self.card() for _ in range(4)))
        self.publish.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_repeated_change_deferred_without_saving(self):
        self.poll(self.card(), self.card(), self.card("A"), self.card("B"))
        self.assertEqual(self.run.call_count, 3)
        self.publish.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_resolution_edited_without_new_events(self):
        old = self.card(resolution={"content": "Нужна проверка"})
        new = self.card(resolution={"content": "Выбор восстановлен"})
        self.poll(old, old, new, new)
        self.assertEqual(self.run.call_count, 3)
        self.assertIn("Выбор восстановлен", self.run.call_args.args[1])
        self.publish.assert_called_once()

    def test_closed_at_each_stage(self):
        for n in range(3):
            with self.subTest(stage=n):
                self.run.reset_mock()
                self.poll(*([self.card()] * n), self.card(status={"id": 9}))
                self.assertEqual(self.run.call_count, n)
                self.publish.assert_not_called()

    def test_incomplete_or_answered_during_review(self):
        partial = self.card()
        partial["coverage"]["details"] = "incomplete"
        self.poll(self.card(), self.card(), partial)
        self.publish.assert_not_called()
        self.notes.side_effect = [False, False, False, True]
        self.poll(self.card(), self.card(), self.card())
        self.publish.assert_not_called()

    def test_volatile_fields_do_not_trigger_new_analysis(self):
        self.poll(*(self.card(image_token=str(i), time_elapsed=i) for i in range(3)))
        self.assertEqual(self.run.call_count, 2)
        self.ocr.assert_called_once()
        self.publish.assert_called_once()

    def test_last_read_before_post(self):
        original = sd.request_version(self.card()["raw_request"]["request"])
        for changes, reason in (({"status": {"id": "9"}}, "skipped_closed"),
                                ({"status": None}, "skipped_unknown_status"),
                                ({"group": {"name": "Other"}}, "skipped_group"),
                                ({"resolution": {"content": "Новое решение"}}, "deferred_changed")):
            with self.subTest(reason=reason):
                api = Mock()
                api.get.side_effect = [{"notes": [], "list_info": {"has_more_rows": False}},
                                       self.card(**changes)["raw_request"]]
                result = sd.publish_note("1", self.brief, api, {}, self.config,
                                         allowed_group_names=["Demo"], expected_version=original)
                self.assertEqual(result["status"], reason)
                self.post.assert_not_called()
                self.assertFalse(list(self.root.iterdir()))

    def test_closed_between_note_and_attachment(self):
        api = Mock()
        note = {"id": "7", **sd.NOTE_FLAGS, "description": "Автономный разбор 1С · SD-1"}
        api.get.side_effect = [{"note": note}, self.card(status={"id": "9"})["raw_request"]]
        with patch.object(sd, "deliver_file") as upload:
            result = sd.attach_files("1", {"status": "sent", "note_id": "7"},
                                     {"analysis.md": b"test"}, api, {}, self.config, ["Demo"])
            self.assertEqual(result["status"], "attachments_skipped")
            upload.assert_not_called()
