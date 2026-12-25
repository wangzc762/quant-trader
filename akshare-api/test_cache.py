import time
import unittest

import main as m


class CacheEvictionTests(unittest.TestCase):
    def setUp(self):
        m._cache.clear()
        m._last_sweep = 0.0
        self._max = m.CACHE_MAX_ENTRIES

    def tearDown(self):
        m.CACHE_MAX_ENTRIES = self._max
        m._cache.clear()

    def test_expired_entry_removed_on_read(self):
        m._cache["a"] = (1, time.time() - 61, 60)
        self.assertIsNone(m._get_cache("a", 60))
        self.assertNotIn("a", m._cache)

    def test_sweep_drops_expired_entries_with_their_own_ttl(self):
        m._cache["old"] = ("x", time.time() - 200, 120)
        m._cache["fresh"] = ("y", time.time() - 200, 3600)
        m._last_sweep = 0.0
        m._set_cache("new", "z", 120)
        self.assertNotIn("old", m._cache)
        self.assertIn("fresh", m._cache)
        self.assertIn("new", m._cache)

    def test_size_cap_evicts_oldest_first(self):
        m.CACHE_MAX_ENTRIES = 3
        for k in "abcde":
            m._set_cache(k, k, 3600)
        self.assertEqual(list(m._cache), ["c", "d", "e"])
        self.assertEqual(m._get_cache("e", 3600), "e")


if __name__ == "__main__":
    unittest.main()
