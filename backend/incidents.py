"""Event episodes driven by valid detector observations, independent of review workflow."""
import asyncio
import time


class IncidentTracker:
    def __init__(self, manager, recovery_seconds=5):
        self.manager = manager
        self.recovery_seconds = recovery_seconds
        self.active = {}
        self.lock = asyncio.Lock()

    @staticmethod
    def key(camera_id, kind, post):
        return camera_id, kind, post

    async def persist(self, event, force=False):
        now = time.monotonic()
        if not force and now - event.get('_episode_saved', 0) < 5:
            return
        if self.manager.store:
            await asyncio.to_thread(self.manager.store.patch_incident, event['id'], event['incident'])
        event['_episode_saved'] = now

    async def finish(self, key, state, ts, reason):
        event = self.active[key]
        incident = event['incident']
        incident.update(state=state, ended_at=ts, end_reason=reason)
        incident.pop('recovery_since', None)
        await self.persist(event, True)
        self.active.pop(key, None)

    async def observe(self, camera_id, rows, ts, interrupted=False):
        async with self.lock:
            by_post = {row.get('id'): row for row in rows}
            for key, event in list(self.active.items()):
                if key[0] != camera_id:
                    continue
                incident = event['incident']
                row = by_post.get(key[2])
                if interrupted or row is None:
                    await self.finish(key, 'interrupted', incident['last_observed_at'], 'observation_gap_or_configuration_change')
                    continue
                state = row['state']
                if state not in ('present', 'absent', 'sleeping'):
                    await self.finish(key, 'interrupted', incident['last_observed_at'], state)
                    continue
                incident['last_observed_at'] = ts
                matching = state == ('absent' if key[1] == 'leave' else 'sleeping')
                if matching:
                    incident.update(state='active', last_abnormal_at=ts)
                    incident.pop('recovery_since', None)
                    incident['duration_seconds'] = max(incident['duration_seconds'], row.get(
                        'absent_seconds' if key[1] == 'leave' else 'sleep_seconds', 0))
                else:
                    incident.setdefault('recovery_since', ts)
                    incident['state'] = 'recovering'
                    if ts - incident['recovery_since'] >= self.recovery_seconds:
                        await self.finish(key, 'recovered', incident['recovery_since'], 'valid_observations')
                        continue
                await self.persist(event)

    async def expire(self, now, max_age=10):
        async with self.lock:
            for key, event in list(self.active.items()):
                incident = event['incident']
                if now - incident['last_observed_at'] > max_age:
                    await self.finish(key, 'interrupted', incident['last_observed_at'], 'observations_stale')

    async def shutdown(self):
        async with self.lock:
            for key, event in list(self.active.items()):
                await self.finish(key, 'interrupted', event['incident']['last_observed_at'], 'monitor_stopped')
