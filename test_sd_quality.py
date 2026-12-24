import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import sd_quality as quality
from sd_worker import harness_version
from sd_note_delivery import confirm, render_note


CFG = dict(groups=["Demo"], closed=["8", "9", "10"], agent_id="7", author="Agent")


def card(name="Решён", status="8", result="Изменили источник данных"):
    return dict(id="2", status=dict(id=status, name=name), group=dict(name="Demo"),
                resolution=dict(content=result, submitted_on={"value": "30"}))


def message(key, ts, role, text):
    data = dict(id=str(key), description=text, added_by=dict(id="7" if role == "agent" else "4"),
                added_time=dict(value=str(ts)), show_to_requester=False)
    return dict(summary=dict(id=str(key), type="notes"), detail=dict(note=data))


def exported(request):
    return dict(errors=[], coverage=dict(details="complete", conversation_pages="complete"),
                raw_request=dict(request=request), events=[
                    message(4, 25, "user", "Нужно изменить источник данных"),
                    message(3, 20, "agent", "Проверить источник"),
                    message(1, 10, "user", "Какая причина?")])


def verdict(ref="resolution", quote="Изменили источник", outcome="partial"):
    return dict(verdict=outcome, topic="source", finding="Частичное совпадение",
                proposal="Проверять источник", test="Сопоставить две ссылки",
                evidence=[dict(ref=ref, quote=quote)])


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.notes = self.root / "sent"
        self.notes.mkdir()
        self.marker = self.notes / "2.q1.json"
        self.item = dict(ticket="2", note_id="3", status="sent", harness="abc")
        self.marker.write_text(json.dumps(self.item))
        self.card = card()
        self.data = exported(self.card)
        self.api = Mock()
        self.api.get.return_value = dict(request=self.card)
        self.export = Mock(return_value=self.data)

    def scan(self, check=False):
        return quality.run(self.api, self.export, CFG, check=check, dest=self.root, directory=self.notes)

    def ctx(self):
        return quality.context(self.card, quality.timeline(self.data, "2", CFG),
                               quality.deliveries(self.notes)["2"][0])

    def test_only_resolved_or_closed_in_configured_scope(self):
        for name in ("Решен", "Решён", "Закрыт", "Closed"):
            self.assertTrue(quality.eligible(card(name), "2", CFG))
        for obj in (card("Отменен"), card("Открыт"), card(status="5"),
                    dict(card(), is_trashed=True), dict(card(), group=dict(name="Other"))):
            self.assertFalse(quality.eligible(obj, "2", CFG))

    def test_read_only_check_and_marker_filter(self):
        (self.notes / "3.json").write_text('{"status":"pending_confirmation"}')
        (self.notes / "2.analysis.md.json").write_text('{"status":"sent"}')
        with patch.object(quality, "review") as review:
            self.assertEqual(self.scan(check=True)["pending"], 1)
            review.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.notes])
        self.api.get.assert_called_once_with("/api/v3/requests/2")

    def test_freshness_and_mention(self):
        ctx = self.ctx()
        self.assertEqual(ctx["question"], "note-1")
        self.assertEqual(ctx["answer"]["ref"], "note-3")
        self.assertEqual([e["timing"] for e in ctx["events"]], ["before", "after", "after"])
        self.assertEqual(quality.validate(verdict(outcome="changed"), ctx)["evidence"], ["resolution"])
        with self.assertRaises(ValueError):
            quality.validate(verdict("note-1", "Какая причина?", "changed"), ctx)

    def test_bad_citations_and_unverified_agent(self):
        ctx = self.ctx()
        for response in (verdict("note-3"), verdict("note-404"), verdict(quote="Выдуманный факт"),
                         dict(verdict(), evidence=[]), dict(verdict(), test="")):
            with self.assertRaises((ValueError, KeyError)):
                quality.validate(response, ctx)
        note = self.data["events"][1]["detail"]["note"]
        note["show_to_requester"] = True
        with self.assertRaises(ValueError):
            self.ctx()
        note.update(show_to_requester=False, added_by={"id": "1"})
        with self.assertRaises(ValueError):
            self.ctx()

    def test_empty_resolution_not_success(self):
        self.card["resolution"]["content"] = "<p>Готово!</p>"
        self.data["events"] = [self.data["events"][1]]
        self.marker.rename(self.notes / "2.json")
        with patch.object(quality, "locate_codex") as cli, patch.object(quality, "appendix", return_value=""):
            self.assertEqual(quality.review(self.ctx())["verdict"], "unknown")
            cli.assert_not_called()

    def test_partial_export_not_scored(self):
        self.data["coverage"]["details"] = "incomplete"
        with patch.object(quality, "review") as review:
            self.assertEqual(self.scan()["failed"], 1)
            review.assert_not_called()
        self.assertFalse((self.root / "2-3.json").exists())

    def test_cache_revisions_and_reopening(self):
        with patch.object(quality, "review", side_effect=lambda ctx: quality.validate(verdict(), ctx)) as model:
            self.assertEqual(self.scan()["reviewed"], 1)
            self.assertEqual(self.scan()["cached"], 1)
            self.data["events"].append(message(5, 40, "user", "Уточнение"))
            self.assertEqual(self.scan()["reviewed"], 1)
            self.assertEqual(model.call_count, 2)
            stored = (self.root / "2-3.json").read_text()
            self.assertNotIn("quote", stored)
            self.assertEqual(json.loads(stored)["version"], "abc")
            self.card["status"]["name"] = "Открыт"
            self.assertEqual(self.scan()["excluded"], 1)
            self.assertNotIn("SD-2", (self.root / "summary.md").read_text(encoding="utf-8"))

    def test_change_during_analysis_never_saved(self):
        self.api.get.side_effect = [dict(request=self.card), dict(request=card(result="Уточнение"))]
        with patch.object(quality, "review", return_value=quality.unknown("Нет данных")):
            self.assertEqual(self.scan()["failed"], 1)
        self.assertFalse((self.root / "2-3.json").exists())

    def test_failed_earlier_answer_does_not_block_followup(self):
        (self.notes / "2.json").write_text(json.dumps(dict(self.item, note_id="8")))
        with patch.object(quality, "review", return_value=quality.unknown("Нет данных")):
            with self.assertLogs(level="ERROR"):
                stats = self.scan()
            self.assertEqual((stats["failed"], stats["reviewed"]), (1, 1))

    def test_separate_verdict_per_answer_count_tickets_once(self):
        (self.notes / "2.json").write_text(json.dumps(dict(self.item, note_id="8")))
        self.data["events"].append(message(8, 5, "agent", "Ранний ответ"))
        with patch.object(quality, "appendix", return_value=""), \
                patch.object(quality, "review", side_effect=lambda ctx: quality.validate(verdict(), ctx)):
            self.assertEqual(self.scan()["reviewed"], 2)
        summary = (self.root / "summary.md").read_text(encoding="utf-8")
        self.assertIn("Оценено ответов — 2. Уникальных заявок — 1", summary)
        self.assertIn("Источник данных и ссылки · заявок 1", summary)

    def test_appendix_requires_sent_digest_and_matching_answer(self):
        brief = "Что произошло — ошибка\n## Как исправить\n1. Проверить."
        details = "Факты"
        path = self.root / "SD-2 — Разбор и решение.md"
        path.write_text(brief + "\n## Подробный разбор\n" + details, encoding="utf-8")
        marker = self.notes / "2.analysis.md.json"
        marker.write_text(json.dumps(dict(status="sent", sha256=quality.sha256(details.encode()).hexdigest())))
        answer = dict(text=quality.clean(render_note("Автономный разбор 1С · SD-2", brief)))
        with patch.object(quality, "ROOT", self.root), patch.object(quality, "STATE_DIR", self.notes):
            self.assertEqual(quality.appendix("2", answer), details)
            assessed = render_note("Автономный разбор 1С · SD-2", quality.assessed_brief(brief))
            self.assertEqual(quality.appendix("2", dict(text=quality.clean(assessed))), details)
            self.assertFalse(quality.appendix("2", dict(text="Другой ответ")))
            marker.write_text('{"status":"sent","sha256":"mismatch"}')
            self.assertFalse(quality.appendix("2", answer))

    def test_unknown_never_promotes_suggestions(self):
        result = quality.validate(verdict(outcome="unknown"), self.ctx())
        self.assertEqual((result["topic"], result["proposal"], result["test"]), ("none", "", ""))

    def test_version_from_delivery_and_local_guide(self):
        guide = self.root / "guide.md"
        guide.write_text("one")
        version = harness_version(dict(guide=guide))
        guide.write_text("two")
        self.assertNotEqual(version, harness_version(dict(guide=guide)))
        note = dict(id="3", show_to_requester=False, description=render_note("Marker", "Answer"))
        confirm(self.marker, note, "2", "Marker", "Answer", harness=version)
        self.assertEqual(quality.deliveries(self.notes)["2"][0]["version"], version)

    def test_isolated_model_and_retry(self):
        ctx = self.ctx()
        with patch.object(quality, "locate_codex", return_value="codex"), \
                patch.object(quality.subprocess, "run", side_effect=[
                    Mock(stdout=b"invalid"), Mock(stdout=json.dumps(verdict()).encode())]) as run:
            self.assertEqual(quality.review(ctx)["verdict"], "partial")
            flags = run.call_args.args[0]
            for flag in ("--ignore-user-config", "--ephemeral", "--no-subagents", "read-only", "shell_tool"):
                self.assertIn(flag, flags)
            self.assertEqual(run.call_count, 2)
