"""Use first *received* road layers to schedule the live views.

The version labels a batch, not the creation time of any individual event.
No inference about visibility or removal may depend on these timers.
"""

import logging
from statistics import median

LOG = logging.getLogger(__name__)
PAINT_GRACE = 5.0
MAX_SECTOR_SHIFT = 30.0
WINDOW = 12


class LayerClock:
    def __init__(self):
        self.views = {}
        self.samples = {}
        self.attempted = {}
        self.forecast = None
        self.forecast_used = None

    def observe(self, view, generation, finished, age):
        previous = self.views.get(view)
        if previous and generation <= previous[0]:
            return
        self.views[view] = generation, finished
        if self.samples and generation < max(self.samples):
            return
        if generation in self.samples and self.samples[generation][0] <= finished:
            return
        self.samples[generation] = finished, age
        if len(self.samples) > WINDOW:
            del self.samples[min(self.samples)]
        self.forecast = None
        if len(self.samples) < 3:
            return
        versions = sorted(self.samples)
        steps = [(b - a).total_seconds() for a, b in zip(versions, versions[1:])]
        period = median(steps)
        # Missed batches, clock discontinuities and irregular versions must
        # not disable the existing bounded stale/incomplete recovery.
        if not 30 <= period <= 120 or steps[-1] != period or steps.count(period) * 2 <= len(steps):
            return
        ages = sorted(sample[1] for sample in self.samples.values())
        early = ages[len(ages) // 5]
        self.forecast = finished + period + early - age
        LOG.info("layer_forecast first=%s version=%s period_s=%.1f early_age_s=%.2f next_in_s=%.2f",
                 view, generation.isoformat(), period, early, self.forecast - finished)

    def catching_up(self, view, png, now):
        """One opportunistic navigation per witnessed lead, including sector to sector."""
        if not self.samples or png is None:
            return None
        newest = max(self.samples)
        if (png >= newest or self.attempted.get(view) == newest
                or self.views.get(view, (png,))[0] >= newest):
            return None
        return self.samples[newest][0] if now - self.samples[newest][0] <= 120 else None

    def painting(self, view, png, now):
        received = self.views.get(view)
        return bool(received and png and received[0] > png and now < received[1] + PAINT_GRACE)

    def wait_for_sector(self, view, generation, city, city_at, now, grace, *, full_frame=False):
        """A single newer batch can arrive naturally. A second one ends the grace.

        Time starts at the earliest sighting of that batch, never at the most
        recent probe. A complete image can establish a healthy view even when
        that window has not yielded a vector response.
        """
        if not full_frame and view not in self.views:
            return False
        newest = max(self.samples, default=generation)
        if city is not None:
            newest = max(newest, city)
        if not 0 < (newest - generation).total_seconds() <= 60:
            return False
        seen = self.samples.get(newest, (None,))[0]
        if city == newest and city_at is not None:
            seen = min(seen, city_at) if seen is not None else city_at
        return seen is not None and now - seen < grace

    def followed(self, view, generation):
        """A peer-triggered reload already targeted this generation or a later one."""
        last = self.attempted.get(view)
        return last is not None and last >= generation

    def sector_deadline(self, view, png, city, requested):
        """Phase an already requested image refresh when this view leads on vectors.

        A PNG can trail the vector stream by multiple batches. Reloading as
        soon as that happens often just fetches the same vector batch again.
        Leave time for the document to load before the predicted release.
        A newer peer immediately ends this wait. The original request bounds
        the shift even if this camera keeps receiving new vectors on its own.
        """
        received = self.views.get(view)
        if (self.forecast is None or received is None or png is None or city is None
                or not png < city <= received[0] or received[0] < max(self.samples)):
            return requested
        return max(requested, min(requested + MAX_SECTOR_SHIFT, self.forecast - PAINT_GRACE))

    def city_deadline(self, png, regular, now, interval):
        """Shift only a healthy, stationary recheck by at most one action slot."""
        lead = self.catching_up("city", png, now)
        if lead is not None:
            return min(regular, lead) if regular is not None else lead
        if regular is None or png is None or not self.samples:
            return regular
        if self.painting("city", png, now):
            return max(regular, self.views["city"][1] + PAINT_GRACE)
        if self.forecast is None or self.forecast_used == max(self.samples) or png != max(self.samples):
            return regular
        return max(regular - interval, min(regular + interval, self.forecast))

    def navigating(self, view, png, now):
        if not self.samples:
            return
        newest = max(self.samples)
        lead = self.catching_up(view, png, now)
        if lead is not None:
            LOG.info("layer_follow view=%s version=%s waited_s=%.2f", view, newest.isoformat(), now - lead)
            self.attempted[view] = newest
        if view == "city" and self.forecast is not None and now >= self.forecast and self.forecast_used != newest:
            self.forecast_used = newest
            LOG.info("layer_forecast_visit version=%s late_s=%.2f", newest.isoformat(), now - self.forecast)
