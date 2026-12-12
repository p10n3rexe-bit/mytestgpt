import json
import time

from .telegram import Rejected, subscribed


class Banned(Rejected):
    pass


def topic_banned(store, user):
    return store.rows("SELECT COUNT(*) AS n FROM topic_warnings WHERE user=?", (user,))[0]["n"] >= 5


def banned(store, user):
    return topic_banned(store, user) or bool(store.rows(
        "SELECT 1 FROM strikes WHERE user=? AND banned_at IS NOT NULL", (user,)
    ))


def record_off_topic(store, job, targets):
    with store.transaction() as con:
        user = job["user"]
        count = con.execute("SELECT COUNT(*) FROM topic_warnings WHERE user=?", (user,)).fetchone()[0]
        if count < 5 and con.execute(
            "INSERT OR IGNORE INTO topic_warnings VALUES (?,?)", (job["id"], user)
        ).rowcount:
            count += 1
            if count == 5:
                con.executemany("INSERT INTO topic_ban_targets(user,chat) VALUES (?,?)",
                                [(user, chat) for chat in targets])
        return count



def channel_event(store, channel, event, update_id):
    old, new = event["old_chat_member"], event["new_chat_member"]
    user, stamp = new["user"]["id"], event["date"]
    try:
        present = subscribed(new)
        voluntary = (subscribed(old) and new.get("status") == "left"
                     and event.get("from", {}).get("id") == user)
    except Rejected:
        return
    with store.transaction() as con:
        previous = con.execute(
            "SELECT date,update_id,present FROM membership WHERE channel=? AND user=?", (channel, user),
        ).fetchone()
        if previous is None or (stamp, update_id) <= (previous["date"], previous["update_id"]):
            return
        con.execute("UPDATE membership SET date=?,update_id=?,present=? WHERE channel=? AND user=?",
                    (stamp, update_id, present, channel, user))
        if not voluntary or previous["present"] == 0 or con.execute(
            "SELECT 1 FROM strikes WHERE user=? AND banned_at IS NOT NULL", (user,),
        ).fetchone():
            return
        inserted = con.execute(
            "INSERT OR IGNORE INTO strike_events VALUES (?,?,?,?,'voluntary_leave')",
            (channel, user, stamp, update_id),
        ).rowcount
        if inserted:
            con.execute("""INSERT INTO strikes VALUES (?,1,NULL)
            ON CONFLICT(user) DO UPDATE SET count=min(3,count+1),
                banned_at=COALESCE(banned_at,CASE WHEN count=2 THEN ? END)""", (user, stamp))


def welcome_transition(store, chat, user, stamp, present, source):
    with store.transaction() as con:
        previous = con.execute("SELECT date,present,source FROM welcomes WHERE chat=? AND user=?",
                               (chat, user)).fetchone()
        if previous:
            if stamp < previous["date"]:
                return False
            if present and previous["present"] and stamp <= previous["date"] + 30:
                return False
            if not present and stamp == previous["date"] and source == "message":
                return False
        con.execute("INSERT OR REPLACE INTO welcomes VALUES (?,?,?,?,?)", (chat, user, stamp, present, source))
        return present


def mark_bot_rights(store, channel, event, update_id):
    key = f"channel_event_{channel}"
    previous = store.kv(key, {})
    version = [event["date"], update_id]
    if version <= previous.get("version", []):
        return
    status = event["new_chat_member"].get("status")
    value = {"version": version, "checked": time.time(),
             "administrator": status in {"creator", "administrator"}, "invalidated": True}
    store.run("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))
