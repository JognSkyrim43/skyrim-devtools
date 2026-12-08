import asyncio
import re
import unittest
from unittest.mock import patch

from skyrim_devtools.use import admission, lecture
from support import Base


class LectureWaitsForDebate(unittest.TestCase):

    def test_blocking_scene_matches_debate_only(self):
        infos = [{"editorID": "MG01LectureScene", "playing": True}, {"editorID": "MG01DebateScene", "playing": True}]
        self.assertEqual(lecture.blocking_scene(infos, lecture.DEBATE_SCENE)["editorID"], "MG01DebateScene")
        self.assertIsNone(lecture.blocking_scene(infos[:1], lecture.DEBATE_SCENE))
        self.assertIsNotNone(lecture.blocking_scene(infos[:1], "any"))
        self.assertIsNone(lecture.blocking_scene([{"editorID": "DebateX", "playing": False}], lecture.DEBATE_SCENE))

    def test_wait_ends_when_the_scene_is_gone(self):
        async def scenario():
            seq = [[{"editorID": "MG01DebateScene", "playing": True}], [{"editorID": "MG01DebateScene", "playing": True}], []]

            async def fake_infos(native, tolfdir):
                return seq.pop(0)

            async def instant(_):
                return None
            with patch.object(lecture, "scene_infos", fake_infos), patch("asyncio.sleep", instant):
                done = await lecture.wait_for_scene_end(None, None, "0001C1A1", lecture.DEBATE_SCENE, 60, poll_s=0)
            self.assertTrue(done["ended"])
            self.assertEqual(done["scenes"], ["MG01DebateScene"])
            seq[:] = [[{"editorID": "MG01DebateScene", "playing": True}]] * 50
            with patch.object(lecture, "scene_infos", fake_infos), patch("asyncio.sleep", instant):
                late = await lecture.wait_for_scene_end(None, None, "0001C1A1", lecture.DEBATE_SCENE, 0, poll_s=0)
            self.assertFalse(late["ended"])
        asyncio.run(scenario())


class LectureDetection(unittest.TestCase):

    NULL_ID = {"formID": "0009152B", "editorID": None, "questEditorID": "MG01", "playing": True}

    def test_null_editor_id_scene_is_known_by_form_id_and_quest(self):
        self.assertTrue(lecture.is_lecture_info(self.NULL_ID))
        self.assertTrue(lecture.is_lecture_info({"formID": "000206C5", "editorID": None}))
        self.assertTrue(lecture.is_lecture_info({"formID": "00099999", "editorID": None, "questEditorID": "MG01"}))
        self.assertFalse(lecture.is_lecture_info({"formID": "00099999", "editorID": None, "questEditorID": "MGRArniel"}))
        self.assertFalse(lecture.is_lecture_info({"formID": "0002002F", "editorID": None, "questEditorID": "MG01"}))
        self.assertEqual(lecture.scene_name(self.NULL_ID), "MG01WardScene")

    def test_wait_for_scene_end_does_not_wait_on_it(self):
        async def scenario():
            async def fake_infos(native, tolfdir):
                return [self.NULL_ID]
            with patch.object(lecture, "scene_infos", fake_infos):
                done = await lecture.wait_for_scene_end(None, None, "0001C1A1", "any", 300, poll_s=0)
            self.assertTrue(done["ended"])
            self.assertEqual(done["lectureScene"], "MG01WardScene")
        asyncio.run(scenario())

    def test_wait_for_lecture_finds_it(self):
        async def scenario():
            async def fake_infos(native, tolfdir):
                return [{"formID": "000206C5", "editorID": None, "playing": True}]

            async def fake_stage(native, quest):
                return 50
            with patch.object(lecture, "scene_infos", fake_infos), patch.object(lecture, "quest_stage", fake_stage):
                found = await lecture.wait_for_lecture(None, "0001C1A1", 5, poll_s=0)
            self.assertTrue(found["found"])
            self.assertEqual(found["phase"], "classroom")
            self.assertEqual(found["stage"], 50)

            async def none(native, tolfdir):
                return []

            async def instant(_):
                return None
            with patch.object(lecture, "scene_infos", none), patch.object(lecture, "quest_stage", fake_stage), \
                    patch("asyncio.sleep", instant):
                late = await lecture.wait_for_lecture(None, "0001C1A1", 0, poll_s=0)
            self.assertFalse(late["found"])
        asyncio.run(scenario())


class LectureDebate(Base):

    def test_ward_step_detection(self):
        self.assertFalse(lecture.at_ward_step([{"formID": "000206C5", "playing": True}], 30))
        self.assertTrue(lecture.at_ward_step([{"formID": "0009152B", "playing": True}], 30))
        # round J: stage 50 holds through the whole lecture, it must not count as the ward step
        self.assertFalse(lecture.at_ward_step([{"formID": "000206C5", "playing": True}], 50))
        self.assertFalse(lecture.at_ward_step([], 50))
        self.assertTrue(lecture.at_ward_step([], 50, cue_seen=True))
        self.assertTrue(lecture.is_ward_cue("Would you mind helping me with the demonstration?"))
        self.assertFalse(lecture.is_ward_cue("I'm not really sure what to think"))

    def test_hall_check(self):
        self.assertTrue(lecture.is_hall({"name": "Hall of the Elements"}))
        self.assertTrue(lecture.is_hall("Hall of the Elements"))
        self.assertFalse(lecture.is_hall({"name": "College of Winterhold Courtyard"}))

    def prepare(self, cell="Hall of the Elements"):
        self.methods("Quest.get", "Dialogue.state", "Dialogue.select", "Dialogue.close", "Player.spells", "Player.state",
                     "Ref.get", "Combat.face")
        self.socket.results.update({"Quest.get": {"stage": 30}, "Dialogue.state": {"open": False},
                                    "Player.spells": {"spells": [{"name": "Lesser Ward"}]},
                                    "Player.state": {"pos": [0, 0, 0], "cell": {"name": cell}}, "Ref.get": {"pos": [0, 0, 0]}})


class AdmissionTable(unittest.TestCase):

    def test_test_table_and_target_never_faralda(self):
        self.assertEqual(admission.test_for_stage(22)[0], "Firebolt")
        self.assertIsNone(admission.test_for_stage(10))
        refs = [{"refID": "00051190", "name": "Faralda target"}, {"refID": "000AAAA1", "name": "Practice Dummy"}]
        self.assertEqual(admission.pick_target(refs, "00051190", r"dummy|target")["refID"], "000AAAA1")
        self.assertIsNone(admission.pick_target(refs[:1], "00051190", r"dummy|target"))
        self.assertIsNone(admission.pick_target(refs, "00051190", None))

    def test_pick_topic_skips_farewell(self):
        import re
        pattern = re.compile("spell", re.I)
        self.assertEqual(admission.pick_topic(["Goodbye.", "Teach me the spell"], pattern), 1)
        self.assertEqual(admission.pick_topic(["Goodbye.", "Hm"], pattern), 1)
        self.assertIsNone(admission.pick_topic(["Goodbye."], pattern))


class AdmissionText(unittest.TestCase):

    def test_test_from_text(self):
        self.assertEqual(admission.test_from_text("The standard spell for this test is the Firebolt.")[1][0], "Firebolt")
        self.assertEqual(admission.test_from_text("Show me Magelight")[0], 20)
        self.assertIsNone(admission.test_from_text("Welcome, what do you want?"))

    def test_chain_follows_text_and_never_complains(self):
        t1 = ["Why would I want to complain about the College?", "What is this place?", "Goodbye."]
        self.assertEqual(admission.pick_chain(t1, set()), 1)
        t2 = ["Why would I want to complain about the College?", "May I enter the College?", "Goodbye."]
        self.assertEqual(admission.pick_chain(t2, {"what is this place?"}), 1)
        self.assertIsNone(admission.pick_chain(t2, {"may i enter the college?"}))
        t3 = ["I want to unravel the mysteries of magic.", "I'll take your test."]
        self.assertEqual(admission.pick_chain(t3, set()), 0)
        self.assertEqual(admission.pick_chain(t3, {t3[0].casefold()}), 1)


if __name__ == "__main__":
    unittest.main()
