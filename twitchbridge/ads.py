"""Twitch-owned ad schedules and explicitly requested ad operations."""
import asyncio
import hashlib
import math
import time
from datetime import datetime
from .errors import BridgeError

API = "https://api.twitch.tv/helix/"
AD_DEFAULTS = {"enabled": False, "leads": [300], "message": "Ads start in {ad_seconds} seconds for about {ad_duration} seconds.", "mode": "chat", "lead_messages": {}, "end_enabled": False,
               "end_message": "The ad break has finished. Welcome back, everyone!", "end_mode": None, "offset": 0}


def ad_time_text(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


def ad_values(seconds, duration):
    seconds, duration = max(1, math.ceil(seconds)), max(0, int(duration))
    return {"ad_seconds": seconds, "ad_duration": duration,
            "ad_minutes": math.ceil(seconds / 60),
            "ad_duration_minutes": format(duration / 60, "g"),
            "ad_time": ad_time_text(seconds), "ad_duration_time": ad_time_text(duration)}


def ad_message(settings, lead):
    return settings.get("lead_messages", {}).get(str(lead), settings.get("message", AD_DEFAULTS["message"]))


def ad_break_tracking(cfg):
    settings = cfg.get("ad_settings", {})
    return bool(settings.get("end_enabled") or (settings.get("enabled") and settings.get("offset", 0) > 0))


def warning_deadline(payload):
    return payload["ad_at"] + payload.get("ad_offset", 0)


class AdsMixin:
    def _warning_schedule(self, gid, cfg):
        schedule = self.ad_cache.get(gid, {})
        if schedule.get("broadcaster_id") != cfg["broadcaster_id"]:
            return schedule
        if not hasattr(self, "ad_warning_targets"):
            self.ad_warning_targets = {}
        previous = self.ad_warning_targets.get(gid)
        offset = cfg.get("ad_settings", {}).get("offset", 0)
        if previous and previous.get("broadcaster_id") == cfg["broadcaster_id"]:
            raw = previous.get("next_ad_at", 0)
            if offset > 0 and raw <= time.time() < raw + offset and schedule.get("next_ad_at") != raw:
                state = self.ad_break_cache.get(gid, cfg.get("ad_break", {}))
                if state.get("broadcaster_id") == cfg["broadcaster_id"] and abs(state.get("start", 0) - raw) <= 60:
                    return {**previous, "fetched": schedule.get("fetched", 0)}
                return {}  # Do not guess a late warning if a snooze could explain the change.
        if schedule.get("next_ad_at", 0) > time.time():
            self.ad_warning_targets[gid] = dict(schedule)
        return schedule

    def _ad_warning_matches(self, cfg, item, schedule):
        if schedule.get("next_ad_at") == item["ad_at"]:
            return True
        offset = item.get("ad_offset", 0)
        if not (offset > 0 and item["ad_at"] <= time.time() < warning_deadline(item)):
            return False
        state = self.ad_break_cache.get(item["guild_id"], cfg.get("ad_break", {}))
        return (state.get("broadcaster_id") == item["broadcaster_id"]
                and abs(state.get("start", 0) - item["ad_at"]) <= 60)

    async def _record_ad_break(self, gid, bid, event):
        try:
            started = datetime.fromisoformat(event["started_at"].replace("Z", "+00:00"))
            if started.tzinfo is None:
                return
            start = started.timestamp()
            duration = int(event["duration_seconds"])
            end = start + duration
            if duration <= 0 or duration > 3600 or start > time.time() + 60:
                return
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            if (not cfg["enabled"] or cfg["broadcaster_id"] != bid
                    or event.get("broadcaster_user_id") != bid or not ad_break_tracking(cfg)):
                return
            if end + cfg.get("ad_settings", {}).get("offset", 0) < time.time() - 60:
                return
            previous = cfg.get("ad_break", {})
            if previous.get("broadcaster_id") == bid and previous.get("start", 0) >= start:
                return
            info = self.stream_cache.get(gid, {})
            stream = info.get("stream") if info.get("broadcaster_id") == bid and time.monotonic() - info.get("fetched", 0) < 60 else None
            state = {"broadcaster_id": bid, "start": start, "end": end, "duration": duration, "claimed": False,
                     "stream_id": stream["id"] if stream else None}
            await group.ad_break.set(state)
            self.ad_break_cache[gid] = state
        self.tools_wakeup.set()

    async def _tick_ad_end(self, gid, cfg, stream):
        settings = cfg.get("ad_settings", {})
        if not settings.get("end_enabled") or not settings.get("end_message", AD_DEFAULTS["end_message"]) or not stream:
            return
        state = self.ad_break_cache.get(gid, cfg.get("ad_break", {}))
        bid = cfg["broadcaster_id"]
        if (state.get("broadcaster_id") != bid or state.get("claimed")
                or (state.get("stream_id") is not None and state["stream_id"] != stream["id"])
                or not 0 <= time.time() - (state.get("end", 0) + settings.get("offset", 0)) <= 60):
            return
        if state.get("stream_id") is None:
            try:
                stream_start = datetime.fromisoformat(stream["started_at"].replace("Z", "+00:00")).timestamp()
                if stream_start > state["start"]:
                    return
            except (KeyError, ValueError, TypeError):
                return
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            latest = await group.all()
            current = latest.get("ad_break", {})
            if (not latest["enabled"] or latest["broadcaster_id"] != bid
                    or not latest.get("ad_settings", {}).get("end_enabled")
                    or current.get("start") != state["start"] or current.get("claimed")
                    or not 0 <= time.time() - (current.get("end", 0) + latest["ad_settings"].get("offset", 0)) <= 60):
                return
            current["claimed"] = True
            await group.ad_break.set(current)
            self.ad_break_cache[gid] = current
        self._enqueue_tool(gid, bid, "ad_end", "adsend",
            latest["ad_settings"].get("end_message", AD_DEFAULTS["end_message"]),
            priority=0, session=stream["id"], revision=latest.get("automation_revision", 0),
            break_start=current["start"], break_end=current["end"] + latest["ad_settings"].get("offset", 0),
            break_duration=current["duration"], ad_offset=latest["ad_settings"].get("offset", 0))

    async def _ad_api(self, gid, method, path, scope, body=None, expected=None):
        async with self.settings_lock:
            cfg = await self.config.guild_from_id(gid).all()
            if not cfg["enabled"] or not cfg["broadcaster_id"] or (expected is not None and cfg["broadcaster_id"] != expected):
                raise BridgeError("The Twitch connection changed or is paused.")
            client_id, auth = await self._role_token(gid, {scope})
            kwargs = {"headers": {"Client-Id": client_id, "Authorization": "Bearer " + auth["access_token"]}}
            if body is None:
                kwargs["params"] = {"broadcaster_id": cfg["broadcaster_id"]}
            else:
                kwargs["json"] = dict(body, broadcaster_id=cfg["broadcaster_id"])
            code, result = await self._request(method, API + path, **kwargs)
            if code != 200 or not result.get("data"):
                raise BridgeError(f"Twitch ad request failed (HTTP {code}). Check eligibility, permissions, cooldown and snoozes.")
            return cfg["broadcaster_id"], result["data"][0]

    async def _refresh_ads(self, gid, expected=None):
        async with self.ad_locks.setdefault(gid, asyncio.Lock()):
            bid, schedule = await self._ad_api(gid, "GET", "channels/ads", "channel:read:ads", expected=expected)
            self.ad_cache[gid] = dict(schedule, broadcaster_id=bid, fetched=time.monotonic())
            return self.ad_cache[gid]

    async def _ad_action(self, gid, action, seconds=60, expected=None):
        async with self.ad_locks.setdefault(gid, asyncio.Lock()):
            if time.monotonic() < self.ad_retry_after.get((gid, action), 0):
                raise BridgeError("Wait for Twitch's ad cooldown before trying again.")
            if action == "run" and seconds not in (30, 60, 90, 120, 150, 180):
                raise ValueError("Choose a commercial length of 30, 60, 90, 120, 150 or 180 seconds.")
            self.ad_pending.add(gid)
            self.ad_cache.pop(gid, None)
            self.ad_retry_after[(gid, action)] = time.monotonic() + 10
            try:
                if action == "snooze":
                    bid, result = await self._ad_api(gid, "POST", "channels/ads/schedule/snooze", "channel:manage:ads", expected=expected)
                    self.ad_cache[gid] = dict(result, broadcaster_id=bid, fetched=time.monotonic())
                    self.ad_pause_until[gid] = time.time() + 300
                    await self.config.guild_from_id(gid).ad_warning_pause_until.set(self.ad_pause_until[gid])
                    text = f"Twitch snoozed the next ad by five minutes. Snoozes left: {result.get('snooze_count', 0)}."
                else:
                    info = await self._stream_info(gid, force=True)
                    if not info["stream"]:
                        raise BridgeError("The broadcaster must be live to run a commercial.")
                    bid, result = await self._ad_api(gid, "POST", "channels/commercial", "channel:edit:commercial", body={"length": seconds}, expected=expected)
                    self.ad_retry_after[(gid, action)] = time.monotonic() + result.get("retry_after", 480)
                    text = f"Twitch started a {result.get('length', seconds)}-second commercial."
                try:
                    _, schedule = await self._ad_api(gid, "GET", "channels/ads", "channel:read:ads", expected=bid)
                    self.ad_cache[gid] = dict(schedule, broadcaster_id=bid, fetched=time.monotonic())
                    at = schedule.get("next_ad_at", 0)
                    text += f" Next ad in {max(0, int(at - time.time()))} seconds." if at else " Twitch has no next ad scheduled."
                except BridgeError:
                    text += " Schedule refresh is pending; the ad action itself succeeded."
                self.tools_wakeup.set()
                return text
            finally:
                self.ad_pending.discard(gid)

    async def _reserve_ad_notice(self, gid, at, lead):
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            notices = cfg.get("ad_notices", {})
            bid = cfg["broadcaster_id"]
            key = f"{bid}:{float(at):.6f}".rstrip("0").rstrip(".")
            history = notices.get("history", {})
            # Migrate the old single-break receipt, normalizing int/float timestamps.
            previous = notices.get("at")
            if previous:
                old_bid, _, old_at = previous.rpartition(":")
                try:
                    previous = f"{old_bid}:{float(old_at):.6f}".rstrip("0").rstrip(".")
                except ValueError:
                    pass
                history.setdefault(previous, list(notices.get("leads", [])))
            leads = history.setdefault(key, [])
            if lead in leads:
                return False
            leads.append(lead)
            while len(history) > 16:
                history.pop(next(iter(history)))
            notices.update(at=key, leads=leads, history=history)
            await group.ad_notices.set(notices)
            return True

    async def _reserve_final_ad_text(self, gid, bid, text):
        """Suppress identical final warnings across small schedule shifts/reloads."""
        async with self._tool_lock(gid):
            group = self.config.guild_from_id(gid)
            cfg = await group.all()
            if not cfg["enabled"] or cfg["broadcaster_id"] != bid:
                return False
            notices = cfg.get("ad_notices", {})
            recent = notices.get("recent_final", {})
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            now = time.time()
            if recent.get("broadcaster_id") == bid and recent.get("text_hash") == digest and 0 <= now - recent.get("time", 0) < 5:
                return False
            notices["recent_final"] = {"broadcaster_id": bid, "text_hash": digest, "time": now}
            await group.ad_notices.set(notices)
            return True
