# Stage 7: anomaly detection

## 1. Your 30-second pitch

> The gateway watches itself. Every minute it compares the last five minutes with
> the previous 24 hours, for error rate, fallback rate, p95 latency and tokens per
> client. I use the median and MAD, so one bad hour doesn't distort what "usual"
> means. I tested it on simulated traffic with injected problems: on holdout data
> it caught 89 of 96 problems with no false alarms.

## 2. How it works

```
event log -> 5-minute windows -> last window vs. 24 hours of windows
                                        |
          unusual?  AND  big enough to matter?  AND  enough requests?
                                        |
                          open alert -> dashboard and log
```

**Code:** `judge` in `app/anomaly.py` is the whole idea in about 40 lines.

## 3. Concepts

### Baselines instead of fixed limits
"Alert when p95 is over 2 s" is wrong for an app that normally takes 3 s and too
late for one that takes 200 ms. A **baseline** learns what is usual for *this*
system. Fixed limits are still right for promises, such as an SLO.

### Median and MAD
- **Mean and standard deviation** are pulled by extreme values. Yesterday's outage
  raises both, so today's outage looks normal. This is called **masking**.
- **Median:** the middle value. **MAD:** the median distance from the median. Up to
  half the data can be bad before they break.

Example, error rates of 1%, 1%, 2%, 1%, 90%: the mean is 19%, the median is 1%.

The score is `(value - median) / (1.4826 x MAD)`, a **robust z-score**. The constant
makes it comparable to a standard deviation for bell-shaped data.

### Unusual is not the same as important
Three checks must all pass:
1. **Unusual:** 6 or more usual variations above the median.
2. **Big enough:** errors rising from 0.0% to 0.5% can be very unusual and still not
   worth waking someone.
3. **Enough data:** 1 failure in 2 requests is not a 50% outage.

### What we measured

| Threshold | Median + MAD: caught, false alarms a day | Mean + SD: caught, false alarms a day |
|---|---|---|
| 3 | 89 of 96, 1.25 | 90 of 96, 2.25 |
| 5 | 88 of 96, 0.25 | 88 of 96, 1.46 |
| **6** | **88 of 96, 0.04** | 88 of 96, 1.17 |
| 8 | 85 of 96, 0.00 | 86 of 96, 1.04 |

Holdout at 6: 89 of 96 caught, no false alarms.

**Be honest about this:** it is simulated traffic, and we designed the simulation.
Real traffic has weekends, launches and stranger failures. It shows that the method
works and how to compare choices, not how it will score in production.

### Alert fatigue
If most alerts are false, people stop reading them, and then miss the real one.
A false alarm therefore costs more than it seems. The same precision and recall
trade-off as Stage 5, with a human on the other end.

### Hysteresis
Alerts open at once but close only after 5 normal minutes. Different rules for
opening and closing stop **flapping**, when a value near the limit switches an
alert on and off. A thermostat works the same way.

### Cold start
A new gateway has no "usual". Until it has one hour of busy windows, error and
fallback rates use fixed limits (25% and 50%), and the others stay silent.
Recommendation systems have the same problem with new users: use a sensible
default until you know more.

### Don't learn from incidents
If an outage lasted long enough, it would *become* the baseline and the alert would
close while everything is still broken. So periods with an alert are left out of
the history. After 24 hours the gateway has no older data, and accepts the new
level as usual.

### Symptoms and early warnings
Error rate is a **symptom**: users are hurting now. Fallback rate is an **early
warning**: users are fine, but the backup is carrying everything.

## 4. When would you use machine learning?

Start with statistics: explainable, no training, works with little data. Consider
more when you have a proven gap:

| Method | Good for |
|---|---|
| Compare with the same hour last week | Daily and weekly patterns |
| Forecasting (Prophet, ARIMA) | Trends and seasons |
| Isolation Forest | Many signals together, unusual combinations |
| Autoencoders, LSTMs | Lots of data and complex patterns, hard to explain |

Interviewers like hearing "I would first check whether the simple version is good
enough, and measure it."

## 5. Weaknesses and improvements

| Weakness | Improvement |
|---|---|
| Quiet gateways (under 20 requests in 5 minutes) are never judged | Longer windows when traffic is low |
| Ignores time of day | Compare with the same hour on earlier days |
| Slow leaks: a small rise every hour is absorbed into "usual" | Also compare with last week |
| A sudden *drop* in traffic is not noticed | Two-sided check on request count |
| Nobody is notified outside the dashboard and log | Webhook, email or Slack |
| If the gateway dies, so does its monitor | An outside service that checks `/health` |

The last one matters most: **a system cannot reliably report its own death.**

## 6. Practice questions

<details><summary>How would you design alerting for a service?</summary>

Start from what users feel: errors and latency against an SLO. Add a few early
warnings. Require enough data and a meaningful size, add hysteresis, and link each
alert to a dashboard and instructions. Track how many alerts led to action.
</details>

<details><summary>Why median and MAD rather than mean and standard deviation?</summary>

History contains earlier incidents. The mean and standard deviation absorb them and
hide new problems; the median and MAD barely move. In our test they caught the same
number of problems with about 29 times fewer false alarms at the same threshold.
</details>

<details><summary>Several servers run the detector. How do you avoid duplicates?</summary>

A unique index allows one open alert per signal, so the database picks one winner.
Closing depends on elapsed time, not on a number of checks, so more servers don't
close alerts sooner. The alternative is electing one leader.
</details>

<details><summary>How do you evaluate a detector without labelled incidents?</summary>

Inject problems into simulated or recorded traffic, replay known past incidents,
and review a sample of alerts by hand. Keep separate data for the final check.
</details>

Try these yourself:
1. Traffic triples because of a successful launch. Should it alert?
2. Which is worse for this gateway: a missed problem or a false alarm?
3. The provider changes its model and p95 is permanently 1 s higher. What happens
   to the alert, and is that right?

## 7. Hands-on experiments

1. **Trigger one:** set `RATE_LIMIT_CAPACITY=100` and
   `GROQ_BASE_URL=http://127.0.0.1:9`, restart, and send 30 requests. Within a
   minute the dashboard shows a fallback alert. On a new gateway "usual" reads "not
   known yet", which is the cold start in action.
2. **Watch it end:** restore the settings, restart, keep sending requests, and see
   how long it takes to close. Why isn't it immediate?
3. **Tune it yourself:** change `THRESHOLD` to 3 and run
   `python -m evals.anomaly_eval`. Would you accept that many false alarms?
4. **Extend it:** add a signal for a sudden drop in traffic. What is "big enough"?
