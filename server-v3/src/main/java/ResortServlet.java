import com.google.gson.Gson;
import model.ResponseMsg;

import javax.servlet.http.HttpServlet;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import javax.sql.DataSource;
import java.io.IOException;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.SQLTransientConnectionException;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

// assignment 4: GET /resorts/{resortID}/leaderboard?day=&limit=&skier=
//
// the live leaderboard is pushed over the WebSocket backplane, and /metrics has the same standings as Q2, but
// neither is usable as an agent tool: a WebSocket is a subscription, not a call you can time out and retry, and
// asking /metrics for a particular resort makes it recompute every analytics query uncached (MetricsServlet's
// "custom" path). so the concierge gets its own endpoint: one range scan of skier_day's primary-key prefix
// (resort_id, day_id), the same scan Q2 does, through the same Hikari pool and bulkhead as /skiers/{id}/stats.
//
// ?skier= also answers "where am I, and what would it take to pass the skier above me" without shipping the
// whole top 100 to the agent: the concierge's context budget can't afford 100 rows, and the question the
// concierge is usually asked ("how do I beat Sam") is about two skiers, not about the top of the board.
public class ResortServlet extends HttpServlet {
  private static final int MAX_LIMIT = 100;
  private static final int MAX_SKIERS = 5;     // the asker and a few friends; keeps the per-skier queries bounded

  // the top n of one resort-day. max(last_ts) OVER () is the whole resort-day's newest activity (window functions
  // are evaluated before ORDER BY / LIMIT), so one scan gives both the standings and how fresh they are - the
  // database trails the live leaderboard by the write-behind delay and the agent has to say so
  private static final String TOP = "SELECT skier_id AS \"skierID\", vertical, runs,"
      + " max(last_ts) OVER () AS \"asOf\" FROM skier_day WHERE resort_id = ? AND day_id = ?"
      + " ORDER BY vertical DESC, skier_id LIMIT ?";

  // one skier's row, by primary key
  private static final String ENTRY = "SELECT runs, vertical, last_ts AS \"lastActivity\" FROM skier_day"
      + " WHERE resort_id = ? AND day_id = ? AND skier_id = ?";

  // that skier's rank and the vertical of the skier directly above, in one scan of the same rows. the tie-break
  // matches TOP's ORDER BY (more vertical first, then the lower skierID), so the two agree
  private static final String RANK = "SELECT count(*) FILTER (WHERE vertical > ? OR (vertical = ? AND skier_id < ?)) + 1"
      + " AS rank, count(*) AS skiers, min(vertical) FILTER (WHERE vertical > ?) AS \"verticalAbove\""
      + " FROM skier_day WHERE resort_id = ? AND day_id = ?";

  private final Gson gson = new Gson();
  private DataSource db;

  @Override
  public void init() {
    db = (DataSource) getServletContext().getAttribute(AppListener.DB_ATTR);
  }

  @Override
  protected void doGet(HttpServletRequest req, HttpServletResponse res) throws IOException {
    res.setContentType("application/json");
    res.setCharacterEncoding("UTF-8");

    String urlPath = req.getPathInfo();
    String[] urlParts = urlPath == null ? new String[0] : urlPath.split("/");
    // /resorts/{resortID}/leaderboard -> ["", "{resortID}", "leaderboard"]
    if (urlParts.length != 3 || !urlParts[2].equals("leaderboard")) {
      res.setStatus(HttpServletResponse.SC_NOT_FOUND);
      res.getWriter().write(gson.toJson(new ResponseMsg("unknown path, expected /resorts/{resortID}/leaderboard")));
      return;
    }

    int resortID;
    int dayID;
    int limit;
    List<Integer> skiers = new ArrayList<>();
    try {
      resortID = bounded(urlParts[1], 1, Topology.NUM_RESORTS, "resortID");
      dayID = req.getParameter("day") == null ? 1 : bounded(req.getParameter("day"), 1, 366, "day");
      limit = req.getParameter("limit") == null ? 10 : bounded(req.getParameter("limit"), 1, MAX_LIMIT, "limit");
      if (req.getParameter("skier") != null) {
        for (String skier : req.getParameter("skier").split(",")) {
          skiers.add(bounded(skier, 1, 100000, "skier"));
          if (skiers.size() > MAX_SKIERS) {
            throw new IllegalArgumentException("at most " + MAX_SKIERS + " skier values");
          }
        }
      }
    } catch (IllegalArgumentException e) {
      res.setStatus(HttpServletResponse.SC_BAD_REQUEST);
      res.getWriter().write(gson.toJson(new ResponseMsg("invalid " + e.getMessage())));
      return;
    }

    try (Connection c = db.getConnection()) {
      List<Map<String, Object>> rows = Db.rows(c, TOP, resortID, dayID, limit);
      String asOf = null;
      List<Map<String, Object>> top = new ArrayList<>();
      int rank = 0;
      for (Map<String, Object> row : rows) {
        asOf = (String) row.remove("asOf");          // the same value on every row; report it once
        Map<String, Object> entry = new LinkedHashMap<>();
        entry.put("rank", ++rank);
        entry.putAll(row);
        top.add(entry);
      }

      Map<String, Object> out = new LinkedHashMap<>();
      out.put("resortID", resortID);
      out.put("dayID", dayID);
      out.put("limit", limit);
      out.put("asOf", asOf);                          // null when nothing is stored for this resort-day yet
      out.put("top", top);
      if (!skiers.isEmpty()) {
        List<Map<String, Object>> standings = new ArrayList<>();
        for (int skierID : skiers) {
          standings.add(standing(c, resortID, dayID, skierID));
        }
        out.put("standings", standings);
      }
      res.setStatus(HttpServletResponse.SC_OK);
      res.getWriter().write(gson.toJson(out));
    } catch (SQLTransientConnectionException e) {
      // the bulkhead, same as /skiers/{id}/stats: every connection is busy, say so now instead of queueing
      res.setStatus(HttpServletResponse.SC_SERVICE_UNAVAILABLE);
      res.getWriter().write(gson.toJson(new ResponseMsg("database busy, try again")));
    } catch (SQLException e) {
      res.setStatus(HttpServletResponse.SC_SERVICE_UNAVAILABLE);
      res.getWriter().write(gson.toJson(new ResponseMsg("database unavailable, try again")));
    }
  }

  // one skier's place on this resort-day: {skierID, found, rank, skiers, runs, vertical, verticalToPassNext}
  private Map<String, Object> standing(Connection c, int resortID, int dayID, int skierID) throws SQLException {
    Map<String, Object> out = new LinkedHashMap<>();
    out.put("skierID", skierID);
    Map<String, Object> entry = Db.row(c, ENTRY, resortID, dayID, skierID);
    if (entry.isEmpty()) {
      out.put("found", false);     // this skier hasn't swiped here today (or the write-behind hasn't caught up)
      return out;
    }
    out.put("found", true);
    int vertical = ((Number) entry.get("vertical")).intValue();
    Map<String, Object> rank = Db.row(c, RANK, vertical, vertical, skierID, vertical, resortID, dayID);
    out.put("rank", rank.get("rank"));
    out.put("skiers", rank.get("skiers"));
    out.putAll(entry);
    // how much more vertical would put this skier past the one directly above. null at rank 1
    Object above = rank.get("verticalAbove");
    out.put("verticalToPassNext", above == null ? null : ((Number) above).intValue() - vertical + 1);
    return out;
  }

  private static int bounded(String value, int min, int max, String name) {
    int parsed;
    try {
      parsed = Integer.parseInt(value.trim());
    } catch (NumberFormatException e) {
      throw new IllegalArgumentException(name);
    }
    if (parsed < min || parsed > max) {
      throw new IllegalArgumentException(name);
    }
    return parsed;
  }
}
