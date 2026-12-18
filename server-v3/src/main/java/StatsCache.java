import com.github.benmanes.caffeine.cache.Cache;
import com.github.benmanes.caffeine.cache.Caffeine;
import com.github.benmanes.caffeine.cache.stats.CacheStats;

import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;

// cache for /stats, keyed by skierID. CACHE_TTL_MS=0 turns it off (baseline runs)
class StatsCache {
  static final Cache<Integer, String> cache = Caffeine.newBuilder()
      .maximumSize(Config.CACHE_MAX_SKIERS)
      .expireAfterWrite(Duration.ofMillis(Math.max(1, Config.CACHE_TTL_MS)))
      .recordStats()
      .build();

  static boolean on() {
    return Config.CACHE_TTL_MS > 0;
  }

  // hits, misses, hit rate and size for /metrics
  static Map<String, Object> counters() {
    CacheStats s = cache.stats();
    Map<String, Object> out = new LinkedHashMap<>();
    out.put("ttlMs", Config.CACHE_TTL_MS);
    out.put("hits", s.hitCount());
    out.put("misses", s.missCount());
    out.put("hitRate", s.hitRate());
    out.put("size", cache.estimatedSize());
    return out;
  }
}
