import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import database as db
import web_app as web
from auth import get_current_agent
from excel_rag_chatbot import AnswerResult, ExcelFaqRagBot, FaqItem

CREAM = "azelaic_cream"
HAND = "urea_hand_cream"
RECORD = {"code": "420R", "made_on": "2026-05-10", "expires_on": "2029-05-10"}
LEGACY = FaqItem("seed", 1, "", "批号420R是真的吗", "批号420R出厂记录", True)


class BatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {"FAQ_EXCEL_PATH": "", "ADMIN_USERNAME": "test-admin",
                                                    "ADMIN_PASSWORD": "unused-test-only"}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(db, "DB_PATH", Path(tmp.name) / "test.db"))
        self.enterContext(patch.object(db.bcrypt, "hashpw", return_value=b"test"))
        self.enterContext(patch.object(db, "print", create=True))
        self.enterContext(patch.object(ExcelFaqRagBot, "_build_semantic_index"))
        self.enterContext(patch.object(web.DocRagBot, "_build_semantic_index"))
        self.enterContext(patch.dict(web.bots, {}, clear=True))
        self.irrelevant = self.enterContext(patch.object(web, "_is_irrelevant_question", return_value=False))
        self.role = "admin"
        self.enterContext(patch.dict(web.app.dependency_overrides, {
            get_current_agent: lambda: {"role": self.role, "id": 1, "display_name": "Test"}
        }))
        db.init_db()
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://test"))
        db.set_setting("global_mode", "auto")

    async def ask(self, question, product=CREAM):
        res = await self.client.post("/api/ask", json={
            "message": question, "product": product, "session_id": "visitor-one"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        return data, dict(db.get_conversation(data["conversation_id"]))

    def assert_handoff(self, data, row):
        self.assertEqual(data["status"], "pending", data)
        self.assertFalse(data["matched"])
        self.assertEqual((row["matched"], row["match_score"]), (0, 0))
        for key in ("matched_answer", "ai_suggested_answer", "final_answer", "auto_send_at"):
            self.assertIsNone(row[key], key)

    async def test_wrong_batch_never_uses_similarity_or_keyword_fallback(self):
        bot = ExcelFaqRagBot.from_items([LEGACY, FaqItem("seed", 2, "", "你好呀", "欢迎")])
        web.bots[CREAM] = bot
        with patch.object(bot, "_semantic_scores", return_value=None), \
             patch.object(bot, "_call_ai_match", side_effect=RuntimeError("offline")) as ai:
            self.assert_handoff(*await self.ask("批号254Q是真的吗"))
            ai.assert_not_called()
            self.irrelevant.assert_not_called()

    async def test_faq_rejects_mismatched_batch_on_create_and_edit(self):
        item = db.create_faq_item(CREAM, question="用法", answer="请看说明")
        bad = {"question": "批号254Q是真的吗", "answer": LEGACY.answer, "shared": True}
        with patch.object(web, "rebuild_bots"):
            create = await self.client.post("/api/agent/faq", json=dict(bad, product_id=CREAM))
            edit = await self.client.put(f"/api/agent/faq/{item}", json=bad)
        self.assertEqual((create.status_code, edit.status_code), (400, 400))
        self.assertEqual(db.count_faq_items(CREAM), 1)
        self.assertEqual(db.get_faq_item(item)["question"], "用法")

    async def save(self, product=CREAM, **kwargs):
        res = await self.client.put(f"/api/agent/batches/{product}", json={**RECORD, **kwargs})
        self.assertEqual(res.status_code, 200, res.text)

    async def test_official_seed_only_and_delete_survives_restart(self):
        web.rebuild_bots()
        self.assertEqual([r["code"] for r in db.list_batches(CREAM)], ["420R"])
        self.assertFalse(db.list_batches(HAND))
        self.assertEqual(db.count_faq_items(CREAM), 66)
        self.assertEqual(db.count_faq_items(HAND), 102)
        for bot in web.bots.values():
            self.assertFalse(any("420R" in it.question + it.answer for it in bot.items))
        data, row = await self.ask("批號４２０ｒ係咪真貨？")
        self.assertIn("2026-05-10", data["answer"])
        self.assertIn("2029-05-10", data["answer"])
        self.assertEqual(row["match_score"], 1)
        self.assert_handoff(*await self.ask("批號254Q"))
        self.assert_handoff(*await self.ask("420R", HAND))
        response = await self.client.delete(f"/api/agent/batches/{CREAM}/420r")
        self.assertEqual(response.status_code, 200)
        db.init_db()
        web.rebuild_bots()
        self.assert_handoff(*await self.ask("420R"))

    async def test_old_database_conflict_retained_but_never_indexed(self):
        source = ExcelFaqRagBot(str(web.BASE_DIR / web.DEFAULT_EXCEL)).parse_items()
        item = next(it for it in source if "420R" in it.question)
        db.create_faq_item(CREAM, item.question, item.answer)
        db.create_faq_item(CREAM, "批号254Q", item.answer, shared=True)
        db.create_faq_item(HAND, "产品介绍", "产品说明")
        web.rebuild_bots()
        self.assertEqual(db.count_faq_items(CREAM), 2)
        self.assertFalse(db.list_batches(CREAM))
        for bot in web.bots.values():
            self.assertFalse(any("420R" in it.answer for it in bot.items))
        for code in ("420R", "254Q"):
            self.assert_handoff(*await self.ask(code))

    async def test_exact_only_across_modes(self):
        await self.save(code="420r")
        for mode in ("auto", "manual", "collab"):
            db.set_setting("global_mode", mode)
            for question in ("批号254Q", "254Q是真的吗", "420Q", "420R1", "1420R", "420R-A",
                             "420 R", "420R A", "420R‑A", "420R和254Q", "批號", "批号420", "LOT 420R/254Q",
                             "手霜批号420R", "批号420R，另一批235", "420R-"):
                with self.subTest(mode=mode, question=question):
                    self.assert_handoff(*await self.ask(question))
            for product in (HAND, None, "unknown"):
                self.assert_handoff(*await self.ask("420R", product))
            with patch.object(web, "_auto_send_after_timeout", return_value=None):
                data, row = await self.ask("批号 420r")
            self.assertEqual((row["matched"], row["match_score"]), (1, 1))
            self.assertEqual(data["status"], "answered" if mode == "auto" else "pending")
            self.assertEqual(bool(row["auto_send_at"]), mode == "collab")
            self.assertEqual(bool(row["final_answer"]), mode == "auto")
        self.irrelevant.assert_not_called()

    async def test_timeout_rechecks_live_data_and_never_overwrites_staff(self):
        db.set_setting("global_mode", "collab")
        for action in ("delete", "edit", "wrong_text", "staff", "send"):
            await self.save()
            with patch.object(web, "_auto_send_after_timeout", return_value=None):
                _, row = await self.ask("批号420R")
            cid = row["id"]
            answer = row["ai_suggested_answer"]
            if action == "delete":
                db.delete_batch(CREAM, "420R")
            if action == "edit":
                await self.save(expires_on="2029-07-01")
            if action == "wrong_text":
                answer = answer.replace("420R", "254Q")
            if action == "staff":
                db.mark_answered(cid, "人工回复", 1)
            await web._auto_send_after_timeout(cid, answer, 0)
            current = db.get_conversation(cid)
            if action in ("send", "staff"):
                self.assertEqual(current["final_answer"], "人工回复" if action == "staff" else answer)
            else:
                self.assert_handoff(dict(current), current)
                url = f"/api/conversations/{cid}"
                status = await self.client.get(url, headers={"X-Chat-Session": "visitor-one"})
                self.assertFalse(status.json()["matched"])
                other = await self.client.get(url, headers={"X-Chat-Session": "visitor-two"})
                self.assertEqual(other.status_code, 404)

    async def test_batch_register_admin_only_and_product_scoped(self):
        await self.save()
        await self.save(HAND, expires_on="2030-01-01")
        db.init_db()
        self.assertIn("2029-05-10", (await self.ask("420R"))[0]["answer"])
        self.assertIn("2030-01-01", (await self.ask("420R", HAND))[0]["answer"])
        path = f"/api/agent/batches/{CREAM}"
        for invalid in ({"code": "420R 254Q"}, {"code": "A"*32+"1"}, {"code": "30ml"},
                        {"made_on": "2025-02-30"}, {"expires_on": RECORD["made_on"]}):
            res = await self.client.put(path, json={**RECORD, **invalid})
            self.assertEqual(res.status_code, 400)
        self.role = "agent"
        for res in (await self.client.get(path), await self.client.put(path, json=RECORD),
                    await self.client.delete(path + "/420R")):
            self.assertEqual(res.status_code, 403)
        self.assertEqual(len(db.list_batches(CREAM)), 1)

    async def test_staff_text_caption_and_push(self):
        self.role = "agent"
        _, row = await self.ask("批号254Q")
        path = f"/api/agent/answer/{row['id']}"
        push = "/api/agent/sessions/visitor-one"
        bad = LEGACY.answer
        responses = [await self.client.post(path, json={"answer": bad}),
                     await self.client.post(push + "/message", json={"content": bad})]
        for base in (path, push):
            responses.append(await self.client.post(base + "/image", data={"caption": bad},
                                                     files={"file": ("image.jpg", b"unused")}))
        for res in responses:
            self.assertEqual(res.status_code, 400)
            self.assertIn("批号", res.json()["detail"])
        self.assertEqual(db.get_conversation(row["id"])["status"], "pending")
        res = await self.client.post(path, json={"answer": "请提供254Q的包装照片"})
        self.assertEqual(res.status_code, 200)

    async def test_normal_questions_and_unexpected_model_output(self):
        with patch.object(web, "_generate_ai_reply", return_value=AnswerResult(
            "30ml，pH5.5", True, 0.89, "规格", "30ml，pH5.5"
        )) as generate:
            self.assertEqual((await self.ask("请问30ml产品的pH5.5合适吗？"))[0]["answer"], "30ml，pH5.5")
            generate.return_value = AnswerResult("批号420R", True, 0.99)
            self.assert_handoff(*await self.ask("请问是正品吗？", HAND))

    async def test_explicit_transfer_and_no_replacing_a_scheduled_question(self):
        await self.save()
        db.set_setting("global_mode", "collab")
        with patch.object(web, "_auto_send_after_timeout", return_value=None):
            _, row = await self.ask("批号420R")
        payload = {"question": "批号254Q", "session_id": "visitor-one"}
        url = f"/api/conversations/{row['id']}/transfer-question"
        self.assertEqual((await self.client.post(url, json=payload)).status_code, 409)
        _, row = await self.ask("转人工")
        url = f"/api/conversations/{row['id']}/transfer-question"
        res = await self.client.post(url, json=payload)
        self.assertEqual(res.status_code, 200)
        current = db.get_conversation(row["id"])
        self.assert_handoff(dict(current), current)
        self.irrelevant.assert_not_called()

    async def test_reload_before_qr_saved_recovers_handoff_without_leaking_drafts(self):
        await self.save()
        for mode, question, expected in (("auto", "254Q", True), ("manual", "420R", True),
                                         ("collab", "420R", False), ("auto", "420R", False)):
            db.set_setting("global_mode", mode)
            with patch.object(web, "_auto_send_after_timeout", return_value=None):
                await self.ask(question)
            history = await self.client.get("/api/conversations/by-session/visitor-one")
            item = history.json()["items"][-1]
            self.assertIs(item["batch_handoff"], expected)
            self.assertNotIn("matched_answer", item)
            self.assertNotIn("ai_suggested_answer", item)
        other = await self.client.get("/api/conversations/by-session/visitor-two")
        self.assertEqual(other.json()["items"], [])

    async def test_upgrade_existing_approved_row_and_preserve_local_edits(self):
        source = ExcelFaqRagBot(str(web.BASE_DIR / web.DEFAULT_EXCEL)).parse_items()
        item = next(it for it in source if "420R" in it.question)
        legacy_id = db.create_faq_item(CREAM, item.question, item.answer)
        db.create_faq_item(CREAM, "用法", "普通问答")
        web.rebuild_bots()
        self.assertEqual(db.get_faq_item(legacy_id)["answer"], item.answer)
        self.assertIn("2029-05-10", (await self.ask("420R"))[0]["answer"])
        result = await self.client.get(f"/api/agent/faq?product_id={CREAM}&q=420R")
        self.assertTrue(result.json()["items"][0]["batch_blocked"])
        await self.save(expires_on="2028-01-01")
        db.init_db()
        web.rebuild_bots()
        self.assertIn("2028-01-01", (await self.ask("420R"))[0]["answer"])

    async def test_register_requires_login(self):
        web.app.dependency_overrides.pop(get_current_agent)
        path = f"/api/agent/batches/{CREAM}"
        for res in (await self.client.get(path), await self.client.put(path, json=RECORD),
                    await self.client.delete(path + "/420R")):
            self.assertIn(res.status_code, (401, 403))
        self.assertFalse(db.list_batches(CREAM))

    async def test_model_selection_and_both_indexes_cannot_return_other_batches(self):
        normal = FaqItem("seed", 2, "", "请问有效期", "查看外盒")
        bot = ExcelFaqRagBot.from_items([normal, LEGACY])
        doc = web.DocRagBot(str(web.BASE_DIR / web.UREA_DOC))
        doc.build_index([normal, LEGACY])
        for engine in (bot, doc):
            engine.load_extra_items([LEGACY])
            self.assertFalse(any("420R" in it.answer for it in engine.items))
            with patch.object(engine, "_semantic_scores", return_value=None) as semantic:
                self.assertFalse(engine.answer("批号254Q是真的吗").matched)
                semantic.assert_not_called()
        with patch.object(bot, "_semantic_scores", return_value=None), \
             patch.object(bot, "_call_ai_match", return_value=(1, "批号420R")):
            self.assertNotIn("420R", bot.answer("请问有效期").text)
        with patch.object(doc, "_semantic_scores", return_value=None), \
             patch.object(doc, "_call_ai_answer", return_value=LEGACY.answer) as generate:
            self.assertFalse(doc.answer("请问有效期").matched)
            generate.assert_called_once()

    async def test_compose_mount_imports_only_identical_original(self):
        original = web.BASE_DIR / web.DEFAULT_EXCEL
        item = next(row for row in ExcelFaqRagBot(str(original)).parse_items() if "420R" in row.question)
        db.create_faq_item(CREAM, item.question, item.answer)
        mounted = db.DB_PATH.parent / "faq.xls"
        with patch.dict("os.environ", {"FAQ_EXCEL_PATH": str(mounted)}):
            mounted.write_bytes(original.read_bytes() + b"custom")
            web.rebuild_bots()
            self.assertFalse(db.list_batches(CREAM))
            mounted.write_bytes(original.read_bytes())
            web.rebuild_bots()
            self.assertEqual([row["code"] for row in db.list_batches(CREAM)], ["420R"])
            self.assert_handoff(*await self.ask("批号254Q"))
