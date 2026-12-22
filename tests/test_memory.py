from __future__ import annotations
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from aira import memory
from aira.config import config
from aira.store import Store

class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.old_store=memory.store
        # The store creates the memory tables as part of its own schema.
        memory.store=Store(Path(self.temp.name)/"test.db")
        self.old_max=config.episode_max_results
        self.old_min=config.episode_min_similarity
        config.episode_max_results=5
        config.episode_min_similarity=0.0

    def tearDown(self):
        memory.store.close()
        memory.store=self.old_store
        config.episode_max_results=self.old_max
        config.episode_min_similarity=self.old_min
        self.temp.cleanup()

    def test_approved_fresh_memory_reset_clears_all_old_state_once_and_preserves_credentials(self):
        from aira import memory as memory_module
        from unittest.mock import patch
        runtime = Path(self.temp.name) / ".aira"
        runtime.mkdir()
        (runtime / "discord.token").write_text("keep-token", encoding="utf-8")
        (runtime / "settings.json").write_text('{"geminiApiKeys":["keep"]}', encoding="utf-8")
        (runtime / "gemini-thought-signatures.json").write_text("old-context", encoding="utf-8")
        chroma = runtime / "chroma"
        chroma.mkdir()
        (chroma / "old-vector.bin").write_bytes(b"old")

        memory.save_memory_vector("old semantic", [1, 0, 0], "u1", "2026-11-25T00:00:00Z", "group:1")
        episode = {"id":"old-episode","text":"old episode","session_key":"group:1",
                   "date":"2026-11-25","period":"night","start_time":"2026-11-25T00:00:00Z",
                   "end_time":"2026-11-25T00:01:00Z","participants":["u1"],
                   "created_at":"2026-11-25T00:01:00Z"}
        memory.save_episode_vector(episode, [1, 0, 0])
        memory.store.save_message("user", "old chat", "2026-11-25T00:00:00Z", "group:1", "u1", "Alice")
        memory.store.save_message("model", "old reply", "2026-11-25T00:01:00Z", "group:1",
                                  None, "Lily", None, "old summary", "lily")
        memory.store.db.execute("INSERT INTO user_profiles(user_id,user_name) VALUES('u1','Alice')")
        memory.store.save_character_relationship("lily", "u1", "old relationship")
        memory.store.db.execute("INSERT INTO turn_state_applied VALUES('group:1','u1','old-time','old-time')")
        memory.store.remember_opening("lily", "group:1", "สวัสดี")
        memory.store.remember_image("lily", "old.png")
        memory.store.set_relationship("lily", "u1", "old note")
        memory.store.add_project_note("p1", "project", "old note", "2026-11-25T00:00:00Z")
        memory.store.db.execute(
            "INSERT INTO character_profile_updates VALUES('group:1','u1','lily','t1','t2')")
        memory.store.db.execute("CREATE TABLE relationships(user_id TEXT PRIMARY KEY, state TEXT)")
        memory.store.db.execute("INSERT INTO relationships VALUES('u1','friend')")
        memory.store.db.execute("CREATE TABLE character_pair_relationships(a TEXT, b TEXT, text TEXT, at TEXT)")
        memory.store.db.execute("INSERT INTO character_pair_relationships VALUES('lily','isla','old','t')")
        memory.store.db.execute("CREATE TABLE scenes(id INTEGER PRIMARY KEY, session_key TEXT, title TEXT)")
        memory.store.db.execute("INSERT INTO scenes(session_key, title) VALUES('group:1','old scene')")

        with patch.object(memory_module, "ROOT", Path(self.temp.name)):
            result = memory_module.reset_persistent_memory_once(runtime)
            self.assertTrue(result["reset"])
            self.assertEqual(result["messages"], 2)
            self.assertEqual(result["semantic_memories"], 1)
            self.assertEqual(result["episodic_memories"], 1)
            self.assertEqual(result["user_profiles"], 1)
            self.assertEqual(result["character_relationships"], 1)
            self.assertEqual(result["turn_state_applied"], 1)
            self.assertEqual(result["relationships"], 1)
            self.assertEqual(result["openings"], 1)
            self.assertEqual(result["image_usage"], 1)
            self.assertEqual(result["agent_relationships"], 1)
            self.assertEqual(result["project_notes"], 1)
            self.assertEqual(result["character_profile_updates"], 1)
            self.assertEqual(result["character_pair_relationships"], 1)
            self.assertEqual(result["scenes"], 1)
            self.assertEqual(memory.count_memories(), 0)
            self.assertEqual(memory.store.db.execute("PRAGMA secure_delete").fetchone()[0], 1)
            self.assertEqual(memory.store.count_messages(), 0)
            self.assertEqual(memory.store.list_profiles(), [])
            self.assertEqual(memory.store.get_character_relationship("lily", "u1"),
                             "ยังไม่เคยสร้างความสัมพันธ์")
            self.assertEqual(memory.store.db.execute("SELECT COUNT(*) FROM turn_state_applied").fetchone()[0], 0)
            self.assertFalse(chroma.exists())
            self.assertFalse((runtime / "gemini-thought-signatures.json").exists())
            self.assertTrue((runtime / "chroma-migration-v1").exists())
            self.assertEqual((runtime / "discord.token").read_text("utf-8"), "keep-token")
            self.assertEqual((runtime / "settings.json").read_text("utf-8"), '{"geminiApiKeys":["keep"]}')
            for table in ("openings", "image_usage", "agent_relationships", "project_notes",
                          "character_profile_updates", "character_pair_relationships", "scenes"):
                self.assertEqual(
                    memory.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            # The reset time is the room's history floor: older Discord lines stay erased.
            self.assertIsNotNone(memory_module.history_floor(runtime))
            self.assertTrue((runtime / "fresh-memory-v2").exists())

            memory.save_memory_vector("new memory", [1, 0, 0], "u2", "2026-11-25T01:00:00Z", "group:1")
            again = memory_module.reset_persistent_memory_once(runtime)
            self.assertFalse(again["reset"])
            self.assertEqual(memory.count_memories(), 1)

    def test_history_floor_is_none_without_a_reset_marker(self):
        runtime = Path(self.temp.name) / ".aira-empty"
        runtime.mkdir()
        self.assertIsNone(memory.history_floor(runtime))

    def test_semantic_memory_is_session_scoped(self):
        memory.save_memory_vector("Alice likes tea",[1,0,0],"1","2026-11-25T00:00:00Z","user:1")
        memory.save_memory_vector("Bob likes coffee",[0,1,0],"2","2026-11-25T00:00:00Z","user:2")
        self.assertEqual(memory.count_memories({"session_key":"user:1"}),1)
        rows=memory.search_memories_by_vector([1,0,0],"user:1",5,0.5)
        self.assertEqual([row["text"] for row in rows],["Alice likes tea"])

    def test_group_character_memories_are_filtered_by_discord_user_id(self):
        memory.save_memory_vector("Alice private fact", [1, 0, 0], "alice", "2026-11-25T00:00:00Z", "group:9:character:lily")
        memory.save_memory_vector("Bob private fact", [0.99, 0.01, 0], "bob", "2026-11-25T00:00:00Z", "group:9:character:lily")
        alice = memory.search_memories_by_vector([1, 0, 0], "group:9:character:lily", 5, 0.0, user_id="alice")
        bob = memory.search_memories_by_vector([1, 0, 0], "group:9:character:lily", 5, 0.0, user_id="bob")
        self.assertEqual([row["text"] for row in alice], ["Alice private fact"])
        self.assertEqual([row["text"] for row in bob], ["Bob private fact"])

    def test_legacy_room_memory_moves_to_lily_without_moving_other_characters(self):
        memory.save_memory_vector("Lily memory", [1, 0, 0], "1", "2026-11-25T00:00:00Z", "group:9")
        memory.save_memory_vector("Nova memory", [0, 1, 0], "1", "2026-11-25T00:00:00Z",
                                  "group:9:character:nova")
        episode = {"id": "old-episode", "text": "Lily episode", "session_key": "group:9",
                   "date": "2026-11-25", "period": "night", "start_time": "2026-11-25T00:00:00Z",
                   "end_time": "2026-11-25T00:01:00Z", "participants": ["1"],
                   "created_at": "2026-11-25T00:01:00Z"}
        memory.save_episode_vector(episode, [1, 0, 0])
        migrated = memory.migrate_character_memory_sessions()
        self.assertEqual(migrated, {"semantic_memories": 1, "episodic_memories": 1})
        self.assertEqual(memory.count_memories({"session_key": "group:9:character:lily"}), 2)
        self.assertEqual(memory.count_memories({"session_key": "group:9:character:nova"}), 1)
        self.assertEqual(memory.migrate_character_memory_sessions(),
                         {"semantic_memories": 0, "episodic_memories": 0})

    def test_episodic_recall_is_limited_to_participating_discord_user(self):
        base = {"text": "shared room episode", "date": "2026-11-25", "period": "night",
                "start_time": "2026-11-25T00:00:00Z", "end_time": "2026-11-25T00:01:00Z",
                "created_at": "2026-11-25T00:01:00Z"}
        memory.save_episode_vector({"id": "alice-episode", "session_key": "group:9:character:lily",
                                    "participants": ["alice"], **base}, [1, 0, 0])
        memory.save_episode_vector({"id": "bob-episode", "session_key": "group:9:character:lily",
                                    "participants": ["bob"], **base}, [0.99, 0.01, 0])
        alice = asyncio.run(memory.recall_episodes([1, 0, 0], "group:9:character:lily", "", user_id="alice"))
        bob = asyncio.run(memory.recall_episodes([1, 0, 0], "group:9:character:lily", "", user_id="bob"))
        self.assertEqual([item["id"] for item in alice], ["alice-episode"])
        self.assertEqual([item["id"] for item in bob], ["bob-episode"])

    def test_episode_participants_include_users_who_spoke_before_character_summary(self):
        memory.store.save_message("user", "Alice asks", "2026-11-25T00:59:00Z", "group:9", "alice", "Alice")
        memory.store.save_message("model", "Lily reply", "2026-11-25T01:00:00Z", "group:9",
                                  None, "Lily", None, "Lily answered Alice", "lily")
        episode = asyncio.run(memory.build_recent_episode(
            "group:9:character:lily", "group:9", "lily",
        ))
        self.assertEqual(episode["participants"], ["alice"])

    def test_episode_history_is_filtered_to_the_character_who_created_it(self):
        memory.store.save_message("model", "Lily text", "2026-11-25T01:00:00Z", "group:9",
                                  None, "Lily", None, "Lily memory", "lily")
        memory.store.save_message("model", "Nova text", "2026-11-25T01:02:00Z", "group:9",
                                  None, "Nova", None, "Nova memory", "nova")
        episode = asyncio.run(memory.build_recent_episode(
            "group:9:character:nova", "group:9", "nova",
        ))
        self.assertEqual(episode["text"], "Nova memory")

    def test_has_memories_reports_only_the_sessions_own_records(self):
        self.assertFalse(memory.has_memories("user:1"))
        memory.save_memory_vector("Tea", [1, 0, 0], "1", "2026-11-25T00:00:00Z", "user:1")
        self.assertTrue(memory.has_memories("user:1"))
        self.assertFalse(memory.has_memories("user:2"))

    def test_memory_crud(self):
        ident=memory.save_memory_vector("Tea",[1,0,0],"1","2026-11-25T00:00:00Z","user:1")
        self.assertEqual(len(memory.list_memories({"user_id":"1"})),1)
        self.assertEqual(memory.delete_memories({"ids":[ident]}),1)
        memory.save_memory_vector("Coffee",[0,1,0],"2","2026-11-25T00:00:00Z","user:2")
        self.assertEqual(memory.clear_memories(),1)
        self.assertEqual(memory.count_memories(),0)

    def test_legacy_records_are_assigned_a_session(self):
        memory.store.db.execute("""INSERT INTO semantic_memories(id,text,embedding_json,user_id,timestamp,session_key,metadata_json)
            VALUES('legacy','Legacy memory','[1,0,0]','42','2026-11-25T00:00:00Z','','{}')""")
        result=asyncio.run(memory.migrate_memory_sessions())
        self.assertEqual(result["backfilled"],1)
        self.assertEqual(memory.list_memories({"session_key":"user:42"})[0]["text"],"Legacy memory")

    def test_delete_requires_scope_and_respects_user_boundary(self):
        base={"text":"Alice event","session_key":"user:1","date":"2026-11-25","period":"night",
              "start_time":"2026-11-25T00:00:00Z","end_time":"2026-11-25T00:00:00Z",
              "participants":["1"],"created_at":"2026-11-25T00:00:00Z"}
        memory.save_episode_vector({"id":"episode-1",**base},[1,0,0])
        memory.save_episode_vector({"id":"episode-2",**{**base,"session_key":"user:2","participants":["2"]}},[0,1,0])
        with self.assertRaises(ValueError): memory.delete_memories()
        self.assertEqual(memory.delete_memories({"ids":["episode-1"],"user_id":"2"}),0)
        self.assertEqual(memory.count_memories({"user_id":"1"}),1)
        self.assertEqual(memory.count_memories({"user_id":"2"}),1)

    def test_episode_count_list_and_delete(self):
        episode={"id":"episode-test-1","text":"Alice event","session_key":"user:1","date":"2026-11-25",
                 "period":"night","start_time":"2026-11-25T00:00:00Z","end_time":"2026-11-25T00:00:00Z",
                 "participants":["1"],"created_at":"2026-11-25T00:00:00Z"}
        memory.save_episode_vector(episode,[1,0,0])
        self.assertEqual(memory.count_memories({"user_id":"1"}),1)
        self.assertEqual(memory.list_memories({"session_key":"user:1"})[0]["type"],"episodic")
        self.assertEqual(memory.delete_memories({"user_id":"1"}),1)
        self.assertEqual(memory.count_memories(),0)

    def test_episode_id_and_grouping_are_deterministic(self):
        ident=memory.episode_id("user:1","2026-11-25T00:00:00Z")
        self.assertEqual(ident,memory.episode_id("user:1","2026-11-25T00:00:00Z"))
        episode=memory.build_episode([
            {"timestamp":"2026-11-25T01:00:00Z","summary":"First event","user_id":"1"},
            {"timestamp":"2026-11-25T01:05:00Z","summary":"Second event","user_id":"2"}],"user:1")
        self.assertIn("First event",episode["text"])
        self.assertIn("Second event",episode["text"])
        self.assertEqual(episode["participants"],["1","2"])

    def test_cosine_similarity_orders_nearest_first(self):
        memory.save_memory_vector("nearest",[1,0,0],"1","2026-11-25T00:00:00Z","user:1")
        memory.save_memory_vector("far",[0,1,0],"1","2026-11-25T00:00:00Z","user:1")
        rows=memory.search_memories_by_vector([1,0,0],"user:1",2)
        self.assertEqual([row["text"] for row in rows],["nearest","far"])

    def test_background_ingestion_saves_and_deduplicates_memory(self):
        with patch.object(memory, "embed", new=AsyncMock(return_value=[1, 0, 0])) as embed_mock:
            asyncio.run(memory.ingest_memory_background(
                "Alice likes tea", "1", "2026-11-25T00:00:00Z", "user:1"))
            asyncio.run(memory.ingest_memory_background(
                "Alice likes tea", "1", "2026-11-25T00:00:00Z", "user:1"))
        # The second ingest is recognised as a repeat before it is even embedded.
        self.assertEqual(embed_mock.await_count, 1)
        self.assertEqual(memory.count_memories({"session_key": "user:1"}), 1)

    def test_background_episode_persistence(self):
        episode = {"id": "episode-background", "text": "Alice event"}
        with patch.object(memory, "build_recent_episode", new=AsyncMock(return_value=episode)) as build, \
             patch.object(memory, "save_episode", new=AsyncMock()) as save:
            asyncio.run(memory.persist_episode_background("user:1"))
        build.assert_awaited_once_with("user:1")
        save.assert_awaited_once_with(episode)


if __name__=="__main__": unittest.main()


class VectorIndexTests(unittest.TestCase):
    """The index must answer exactly what a full scan would, and stay fast when it does not."""

    def _index(self, count, dim=8):
        from aira.memory_index import VectorIndex
        import random
        generator = random.Random(11)
        index = VectorIndex()
        for number in range(count):
            vector = [generator.uniform(-1, 1) for _ in range(dim)]
            index.add(f"m{number}", vector, {"text": f"memory {number}", "group": "a"},
                      facets={"group": "a" if number % 2 else "b"})
        return index, generator

    def test_a_small_index_answers_like_a_full_scan(self):
        from aira.memory_index import VectorIndex, cosine
        index, generator = self._index(200)
        query = [generator.uniform(-1, 1) for _ in range(8)]
        found = [ident for _, ident, _ in index.search(query)][:5]
        scored = sorted(((cosine(query, index._vectors[row]), index._ids[row])
                         for row in range(len(index._ids))), reverse=True)
        self.assertEqual(found, [ident for _, ident in scored[:5]])

    def test_a_large_index_still_finds_the_nearest_one(self):
        import aira.memory_index as module
        with patch.object(module, "EXACT_SCAN_LIMIT", 50), \
             patch.object(module, "CANDIDATE_LIMIT", 20):
            index, generator = self._index(400)
            nearest = index._vectors[17]
            found = index.search(list(nearest))
        self.assertEqual(found[0][1], "m17")

    def test_a_facet_narrows_the_search(self):
        index, generator = self._index(20)
        query = [generator.uniform(-1, 1) for _ in range(8)]
        found = index.search(query, facets={"group": "a"})
        self.assertTrue(found)
        self.assertTrue(all(payload["group"] == "a" for _, _, payload in found))

    def test_a_packed_vector_reads_back_and_old_json_still_loads(self):
        import json as json_module
        vector = [0.25, -0.5, 0.75]
        self.assertEqual(memory.unpack_vector(memory.pack_vector(vector)), vector)
        self.assertEqual(memory.unpack_vector(json_module.dumps(vector)), vector)
