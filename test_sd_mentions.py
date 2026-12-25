import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sd_mentions as mentions
import sd_note_delivery as delivery
import sd_worker as worker


ANSWER = ("Оценка ИИ — Вывод основан на проверенных данных.\n## Анализ\nВ модуле документа.\n"
          "## Решение для специалиста\n- Проверить условие отбора.\n## Вопросы для уточнения\nУточнений нет.")
UNKNOWN = ("Оценка ИИ — Недостаточно данных для решения.\n## Анализ\nНужна дата.\n"
           "## Решение для специалиста\n- Сверить дату.\n## Вопросы для уточнения\n1. Когда был сбой?")
HYPOTHESIS = ("Оценка ИИ — Гипотеза. Требуется проверка.\n## Анализ\nИтог не меняется. "
              "Гипотеза — ограничен период.\n## Решение для специалиста\n- Сверить период.\n"
              "## Вопросы для уточнения\nУточнений нет.")
TAG = '<span contenteditable="false" mention="7" mention-type="user">@Agent</span>'
CONFIG = {"agent_id": "7", "author": "Agent", "groups": ["Demo"], "closed": ["8", "9"],
          "notes_api_key": "dummy"}


def note(key, ms, text=TAG, author="4", public=False):
    return {"id": str(key), "added_time": {"value": str(ms)}, "added_by": {"id": author},
            "description": text, "show_to_requester": public}


def request(status="1", group="Demo"):
    return {"id": "2", "group": {"name": group}, "created_time": {"value": "1"},
            "last_updated_time": {"value": "20"}, "has_notes": True,
            "request_type": {"name": "Запрос на изменение"}, "subject": "Плановый релиз",
            "status": {"id": status}}


class MentionTests(unittest.TestCase):
    def test_only_native_internal_mentions(self):
        for text in ("@Agent вопрос", '<span mention="70">Имя</span>',
                     '<span data-mention="7">Имя</span>', TAG.replace('user', 'group'),
                     '&lt;span mention="7"&gt;', '<blockquote>' + TAG + '</blockquote>'):
            self.assertFalse(mentions.pending_questions([note(1, 10, text)], "7", 5))
        for public in (True, None):
            self.assertFalse(mentions.pending_questions([note(1, 10, public=public)], "7", 5))
        self.assertFalse(mentions.pending_questions([note(1, 10)], "7", 11))
        self.assertTrue(mentions.pending_questions([note(1, 10)], "7", 10))

    def test_chronology_not_list_order(self):
        notes = [note(5, 15), note(1, 9), note(3, 10), note(2, 10, author="7"), note(4, 14)]
        self.assertEqual([q.note_id for q in mentions.pending_questions(notes, "7", 1)], ["4", "5"])
        notes.append(note(6, 16, author="7"))
        self.assertFalse(mentions.pending_questions(notes, "7", 1))
        notes.append(note(8, 17, TAG + " Ещё вопрос"))
        self.assertEqual(mentions.pending_questions(notes, "7", 1)[0].note_id, "8")

    def test_missing_html_and_paginated_notes(self):
        api = Mock()
        row = note(3, 11)
        del row["description"]
        api.get.side_effect = [
            {"notes": [row], "list_info": {"has_more_rows": True}},
            {"notes": [note(2, 10, author="7")], "list_info": {"has_more_rows": False}},
            {"note": note(3, 11)}]
        questions, answered = mentions.note_activity(api, "2", "7", 5)
        self.assertTrue(answered)
        self.assertEqual(questions[0].note_id, "3")
        self.assertEqual(api.get.call_args.args[0], "/api/v3/requests/2/notes/3")
        api.get.side_effect = [{"notes": [row], "list_info": {"has_more_rows": True}}] * 2
        with self.assertRaises(ValueError):
            mentions.note_activity(api, "2", "7", 5)

    def test_old_ticket_new_activity_only_open_in_scope(self):
        api = Mock()
        rows = [request(), dict(request("9"), id="3"), dict(request(group="Other"), id="4"),
                dict(request(), id="5", has_notes=False), dict(request("8"), id="6")]
        api.get.return_value = {"requests": rows, "list_info": {"has_more_rows": False}}
        self.assertEqual(mentions.updated_tickets(api, CONFIG, 10), {"2"})
        info = json.loads(api.get.call_args.args[1]["input_data"])["list_info"]
        self.assertEqual(info["sort_field"], "last_updated_time")

    def test_followup_requires_assessment(self):
        for body in ("Проверить.", "Оценка ИИ — 97%\nПроверить.", ANSWER.splitlines()[0]):
            with self.subTest(body=body), self.assertRaises(delivery.UnverifiedAdvice):
                delivery.checked_answer(body)
        for label in delivery.ASSESSMENTS.values():
            self.assertIn(delivery.ASSESSMENT_PREFIX + label, worker.QUESTION_REVIEW)

    def test_multiple_answers_have_independent_assessments(self):
        mixed = ANSWER + "\n\n" + UNKNOWN
        self.assertEqual(delivery.checked_answer(mixed, 2), mixed)
        for bad in (ANSWER, mixed.replace("Нужна дата.", ""), mixed.replace("В модуле", "Вероятно, в модуле")):
            with self.assertRaises(delivery.UnverifiedAdvice):
                delivery.checked_answer(bad, 2)

    def test_followup_marks_each_answer_without_forcing_theme(self):
        mixed = "\n\n".join((ANSWER, HYPOTHESIS, UNKNOWN))
        markup = delivery.render_note("SD-1", delivery.checked_answer(mixed, 3))
        self.assertNotIn("style=", markup)
        self.assertIn("<p>🟢 Оценка ИИ — Вывод основан на проверенных данных.</p>", markup)
        self.assertIn("<p>🟡 Оценка ИИ — Гипотеза. Требуется проверка.</p>", markup)
        self.assertIn("<p>🔴 Оценка ИИ — Недостаточно данных для решения.</p>", markup)
        self.assertIn("<li>Сверить период.</li>", markup)
        self.assertEqual(markup.count("<h3>Анализ</h3>"), 3)
        steps = "\n" + delivery.USER_STEPS + "\n1. Выберите период."
        for answer in (HYPOTHESIS, UNKNOWN):
            with self.assertRaises(delivery.UnverifiedAdvice):
                delivery.checked_answer(ANSWER + "\n" + answer + steps, 2)

    def test_long_followup_preserves_all_text_and_checks(self):
        body = ", ".join(f"документ {i}" for i in range(250))
        answer = ANSWER.replace("В модуле документа.", body)
        markup = delivery.render_note("SD-1", delivery.checked_answer(answer))
        self.assertIn(body, delivery.note_text(markup))
        for invalid in ("   ", answer + " SD_READ_FAILED", answer + " Вероятно, сбой."):
            with self.assertRaises(ValueError):
                delivery.checked_answer(invalid)

    def test_followup_gets_independent_marker_and_private_reply(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(delivery, "STATE_DIR", Path(tmp)), \
                patch.object(delivery, "post_note") as post:
            (Path(tmp) / "2.json").write_text('{"status":"sent"}', encoding="utf8")
            api = Mock()
            history = [note(1, 9, author="7"), note(3, 12)]
            card = request()
            questions = mentions.pending_questions(history, "7", 10)
            def send(client, config, path, body):
                history.append(note(4, 15, body, author="7"))
                return {"note": history[-1]}
            def get(path, params=None):
                if path.endswith("/notes"):
                    return {"notes": history, "list_info": {"has_more_rows": False}}
                if path.endswith("/notes/4"):
                    return {"note": history[-1]}
                return {"request": card}
            post.side_effect = send
            api.get.side_effect = get
            def publish():
                return delivery.publish_answer("2", ANSWER, api, {}, CONFIG, questions,
                                               10, delivery.request_version(card))
            self.assertEqual(publish()["status"], "sent")
            self.assertTrue((Path(tmp) / "2.q3.json").exists())
            self.assertIn("Примечание №3", post.call_args.args[-1])
            self.assertIn("🟢 Оценка ИИ — Вывод основан", post.call_args.args[-1])
            self.assertFalse(any(delivery.NOTE_FLAGS.values()))
            publish()
            post.assert_called_once()
            self.assertFalse(mentions.note_activity(api, "2", "7", 10)[0])

    def test_closure_or_change_before_post_prevents_reply(self):
        q = note(3, 12)
        questions = mentions.pending_questions([q], "7", 10)
        for card, notes, reason in [(request("9"), [q], "skipped_closed"),
                                    (request(group="Other"), [q], "skipped_group"),
                                    (request(), [q, note(4, 15)], "deferred_changed"),
                                    (request(), [q, note(4, 16, author="7")], "deferred_changed")]:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(delivery, "STATE_DIR", Path(tmp)), patch.object(delivery, "post_note") as post:
                api = Mock()
                page = {"notes": notes, "list_info": {"has_more_rows": False}}
                api.get.side_effect = [page, page, {"request": card}]
                result = delivery.publish_answer("2", ANSWER, api, {}, CONFIG, questions,
                                                 10, delivery.request_version(request()))
                self.assertEqual(result["status"], reason)
                post.assert_not_called()
                self.assertFalse(list(Path(tmp).iterdir()))

    def test_followup_preserves_unproven_premise_in_both_prompts(self):
        previous = "Гипотеза — две строки пропущены при заполнении отчёта."
        question = "По каким заказам пропущены суммы?"
        notes = [note(1, 10, previous, author="7"), note(2, 12, TAG + " " + question)]
        card = {"events": [{"detail": {"note": n}} for n in notes],
                "questions": [vars(q) for q in mentions.pending_questions(notes, "7", 10)]}
        guide = (worker.ROOT / "guide.md").read_text(encoding="utf-8-sig")
        example = guide.split("### Если вопрос опирается на прежнюю гипотезу")[1].split("\n\n## Проверки")[0]
        answer = example[example.index("Оценка ИИ — "):].strip()
        self.assertTrue(answer.startswith("Оценка ИИ — Гипотеза. Требуется проверка."))
        self.assertIn("Пропуск строк не подтверждён", answer)
        self.assertIn("заказам А и Б", answer)
        self.assertIn("версия об их пропуске опровергнута", answer)
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)), \
                patch.object(worker, "run_analysis", side_effect=[
                    "@review Проверить участие строк в итоге.\n" + HYPOTHESIS, answer]) as run:
            target = Path(tmp) / "answer.md"
            worker.create_report("2", target, "codex", card)
            draft, review = [call.args[1] for call in run.call_args_list]
            for prompt in (draft, review):
                self.assertIn(previous, prompt)
                self.assertIn(question, prompt)
                self.assertIn("Без новых доказательств сохрани статус гипотезы", prompt)
                self.assertIn("Совпадение сумм само по себе не доказывает", prompt)
            self.assertIn("не называй их пропущенными", review)
            self.assertIn("Проверить участие строк в итоге.", review)
            self.assertIn(worker.ANSWER_FORMAT, review)
            self.assertEqual(target.read_text(encoding="utf-8"), answer)

    def test_only_confirmed_reference_answers_skip_review(self):
        q = {"description": TAG + " Где инструкция?"}
        open_question = ANSWER.replace("Уточнений нет.", "1. Уточните базу?")
        steps = ANSWER + "\n" + delivery.USER_STEPS + "\n1. Выберите период."
        for route, body, questions, reason in (
            ("@simple", ANSWER, [q], None),
            ("@simple", ANSWER + "\n" + ANSWER, [q, q], None),
            ("@review Расхождение в правах", ANSWER, [q], "requested"),
            ("@simple", ANSWER, [{"description": TAG + "&nbsp;"}], "mention_only"),
            ("@simple", ANSWER, [q, q], "format"),
            ("@simple", ANSWER + "\n" + HYPOTHESIS, [q], "assessment"),
            ("@simple", UNKNOWN, [q], "assessment"),
            ("@simple", steps, [q], "action_or_question"),
            ("@simple", open_question + "\n" + ANSWER, [q], "action_or_question"),
            ("@simple", ANSWER.replace("В модуле", "Вероятно, в модуле"), [q], "format"),
            ("@simple", ANSWER.replace("В модуле", "@review В модуле"), [q], "format"),
            ("@simple", "", [q], "format"),
            ("", ANSWER, [q], "format"),
        ):
            with self.subTest(route=route, body=body, reason=reason):
                self.assertEqual(worker.question_review_reason(route, body, questions), reason)

    def test_conflicting_counts_override_verified_assessment(self):
        question = {"description": TAG + " Где инструкция и у кого есть права?"}
        card = {"questions": [question], "events": [{"detail": {"note": note(5, 20, "Три пользователя")}}]}
        draft = ANSWER.replace("В модуле документа.", "Два пользователя.")
        final = ANSWER.replace("В модуле документа.", "Три назначения у двух пользователей.")
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)), \
                patch.object(worker, "run_analysis", side_effect=[
                    "@review Проверить совмещение профилей.\n" + draft, final]) as run, \
                self.assertLogs(level="INFO") as logs:
            target = Path(tmp) / "answer.md"
            worker.create_report("2", target, "codex", card)
            first, review = [call.args[1] for call in run.call_args_list]
            self.assertIn("уникальным ссылкам", first)
            self.assertIn("Проверить совмещение профилей.", review)
            self.assertIn(worker.QUESTION_REVIEW, review)
            self.assertEqual(target.read_text(encoding="utf8"), final)
            self.assertIn("review=requested", " ".join(logs.output))
            self.assertNotIn("профилей", " ".join(logs.output))

    def test_changed_card_requires_targeted_review_then_stable_version(self):
        card = {"raw_request": {"request": request()}, "questions": [{"description": TAG + " Кто?"}]}
        latest = dict(card, events=[{"detail": {"note": note(5, 20, "Другой подсчёт")}}])
        revised = ANSWER.replace("В модуле документа.", "Проверено по ссылкам.")
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)), \
                patch.object(worker, "run_analysis", side_effect=["@simple\n" + ANSWER, revised]) as run:
            target = Path(tmp) / "answer.md"
            version = worker.create_report("2", target, "codex", card, refresh=Mock(return_value=latest))
            self.assertEqual(version, delivery.request_version(latest["raw_request"]["request"]))
            first, review = [call.args[1] for call in run.call_args_list]
            self.assertNotIn("Другой подсчёт", first)
            self.assertIn("Другой подсчёт", review)
            self.assertIn(worker.QUESTION_REVIEW, review)
            self.assertIn("карточка изменилась", review)
            self.assertEqual(target.read_text(encoding="utf8"), revised)

    def test_unstable_or_incomplete_card_never_saves_fast_answer(self):
        card = {"questions": [{"description": TAG + " Кто?"}]}
        for versions, reason in (([dict(card), dict(card)], "deferred_changed"),
                                 ([worker.SkipAnalysis("deferred_incomplete")], "deferred_incomplete"),
                                 ([worker.SkipAnalysis("skipped_closed")], "skipped_closed")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(worker, "ROOT", Path(tmp)), \
                    patch.object(worker, "run_analysis", side_effect=["@simple\n" + ANSWER, ANSWER]):
                target = Path(tmp) / "answer.md"
                with self.assertRaisesRegex(worker.SkipAnalysis, reason):
                    worker.create_report("2", target, "codex", card, refresh=Mock(side_effect=versions))
                self.assertFalse(target.exists())

    def test_unmarked_draft_and_invalid_review_cannot_bypass_checks(self):
        card = {"questions": [{"description": TAG + " Кто?"}]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)), \
                patch.object(worker, "run_analysis", side_effect=[
                    ANSWER, "@simple\n" + ANSWER, "Нет разделов"]) as run:
            target = Path(tmp) / "answer.md"
            with self.assertRaises(delivery.UnverifiedAdvice):
                worker.create_report("2", target, "codex", card)
            self.assertEqual(run.call_count, 3)
            self.assertFalse(target.exists())

    def test_poll_direct_mode_and_read_only_check(self):
        notes = [note(1, 8, author="7"), note(3, 12, TAG + " Где искать?")]
        export = Mock(return_value={
            "raw_request": {"request": request()}, "errors": [],
            "coverage": {"conversation_pages": "complete", "details": "complete"},
            "events": [{"detail": {"note": n}} for n in notes]})
        api = Mock()
        api.get.return_value = {"notes": notes, "list_info": {"has_more_rows": False}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)), \
                patch.object(worker, "STATE_DIR", Path(tmp)), patch.object(worker, "collect_images", return_value={}), \
                patch.object(worker, "candidates", return_value=[]), \
                patch.object(worker, "updated_tickets", return_value={"2"}), \
                patch.object(worker, "run_analysis", return_value="@simple\n" + ANSWER) as run, \
                patch.object(worker, "publish_answer", return_value={"status": "sent"}) as reply, \
                patch.object(worker, "publish_note") as primary:
            jobs, complete = worker.scan(api, 10, CONFIG, check=True)
            self.assertTrue(complete)
            self.assertEqual(jobs, [worker.Job("2", "3")])
            export.assert_not_called()
            run.assert_not_called()
            worker.process_ticket(jobs[0], api, 10, "codex", {"export": export}, CONFIG, {})
            self.assertEqual(export.call_count, 2)
            run.assert_called_once()
            self.assertIn(worker.QUESTION_FIRST, run.call_args.args[1])
            self.assertIn(worker.DIAGNOSTIC_RULES, run.call_args.args[1])
            self.assertIn(worker.ANSWER_FORMAT, run.call_args.args[1])
            self.assertNotIn("Составь техническую справку", run.call_args.args[1])
            self.assertIn('"questions":', run.call_args.args[1])
            for call in run.call_args_list:
                self.assertIn(worker.CASE_RULES, call.args[1])
                self.assertIn('"chronology":', call.args[1])
            self.assertIn("Где искать?", run.call_args.args[1])
            self.assertNotIn(worker.REVIEW_PROMPT, run.call_args.args[1])
            self.assertEqual(reply.call_args.args[1], ANSWER)
            primary.assert_not_called()
            notes.append(note(4, 15, "Ответ", author="7"))
            self.assertEqual(worker.scan(api, 10, CONFIG), ([], True))
            reply.assert_called_once()
