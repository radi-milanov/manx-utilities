# Manx Utilities for Home Assistant

Brings your **Manx Utilities Smart Living** electricity meter into Home Assistant: kWh and cost in the **Energy dashboard** (matching the Manx Utilities app), plus sensors for today, this week, this month and this year, and, on prepayment meters, your **credit balance** and **days of credit left**.

> **Unofficial.** This is a community project. It is not made, endorsed or supported by Manx Utilities. It talks to the same web service the Manx Utilities app uses, which is not a published public API and could change without notice.

## What you get

| Sensor | Notes |
|---|---|
| kWh today / yesterday | From the half-hourly meter readings |
| Cost today / yesterday | Energy cost plus the daily standing charge, as in the app |
| kWh and cost this week | The week starts on Monday, as in the app |
| kWh and cost this month | |
| kWh and cost this year / last year | From the monthly totals (4 requests a day). Monthly cost includes the standing charge |
| Credit balance, Days of credit left | Prepayment accounts only. Days left is the balance divided by your average daily cost over the last three full days |
| Unit rate, Standing charge | From your tariff (unit rate shows *unknown* if the tariff has several rates) |
| Data up to, Last poll | Diagnostics: the end of the newest half hour with real readings (so you can see how far behind the meter data is), and when the integration last polled |

It also keeps two long-term statistics up to date for the Energy dashboard, hour by hour, which is the part that makes the Energy dashboard match the app:

- `manx_utilities:grid_kwh` (energy)
- `manx_utilities:grid_cost` (cost in GBP)

The **Unit rate** sensor can be used as the electricity price in the Energy dashboard ("Use an entity with the current price").

**More than one account:** the first account keeps the ids above, so nothing changes for existing installs. Any further account (for example a friend's, on a separate Home Assistant is the normal case, but several on one is fine) gets its own pair, `manx_utilities:<key>_grid_kwh` and `..._grid_cost`, so the accounts never overwrite each other. The key is shown in the statistic's name.

**Diagnostics:** *Settings, Devices & services, Manx Utilities, Download diagnostics* gives a file you can share when asking for help. Your email, password and meter ids are removed from it.

## Install

You need Home Assistant **2026.2 or newer** (that is the version it was tested on) and your Manx Utilities Smart Living email and password.

### With HACS (recommended)

1. In HACS choose the three dots, then **Custom repositories**.
2. Add `https://github.com/radi-milanov/manx-utilities` with category **Integration**.
3. Install **Manx Utilities**, then **restart Home Assistant** (Settings, System, Restart).

### Manually

1. Copy the folder `custom_components/manx_utilities` from this repository into the `custom_components` folder of your Home Assistant configuration (create it if it does not exist).
2. Restart Home Assistant fully.

## Set up

1. Settings, Devices & services, **Add integration**, search for **Manx Utilities**.
2. Enter your email and password. The integration finds your electricity meter by itself. If your account has more than one, you choose which to track.
3. Wait a minute. The sensors appear under one device called *Manx Utilities*.

Your password is stored in Home Assistant's own configuration, like any other integration. The short-lived login token is only kept in memory. Nothing is sent anywhere except to Manx Utilities.

### Add it to the Energy dashboard

1. Settings, Dashboards, **Energy**, then under *Electricity grid* choose **Add consumption**.
2. Pick **Manx Utilities Grid**.
3. Choose **Use an entity tracking the total costs** and pick **Manx Utilities Grid Cost**.

Do not add a separate standing-charge entry: the daily standing charge is already inside the cost.

### Load your history (once)

The Energy dashboard only has the last few days until you import the past. In Developer tools, **Actions**, run **Manx Utilities: Import history**. Leave *Start date* empty to start in March 2023, or enter the day your smart meter was installed. It reads your history in small pieces, takes a few minutes and tells you when it has finished, including any month it could not match up with the app's monthly figure. It is safe to run again, and running it again is how you pick up improvements to the history.

## Good to know

- **Updates** every 15 minutes. The meter itself delivers its readings to Manx Utilities a little behind real time. Home Assistant often shows new data before the app does.
- **Outages.** If Home Assistant is off for up to about 3 days, the next update fills the gap on its own. For up to 60 days it fills in the missing days from the meter and tells you with a notification. For longer gaps it asks you to run *Import history*.
- **Changed your password?** Settings, Devices & services, Manx Utilities, the three dots, **Reconfigure**. If you forget, Home Assistant will ask you after the next failed login.
- **Cost** in the Energy dashboard is the energy cost from the meter's half-hourly cost series plus your daily standing charge. The tariff only goes back to a certain date, so for earlier months *Import history* works the standing charge out from the app's monthly totals (the app's monthly cost includes it) and spreads it over each month's days. Monthly and yearly totals then match the app; individual old days can be off by a few pence.
- **Credit sensors** only exist if your account has a working prepayment balance.
- **Timezone.** Times follow the Isle of Man clock.

## Example automations

Replace `notify.mobile_app_YOUR_PHONE` with your own service. In Developer tools, Actions, type `notify.` to see its exact name.

Low credit:

```yaml
alias: Manx Utilities low credit
triggers:
  - trigger: numeric_state
    entity_id: sensor.manx_utilities_credit_balance
    below: 10
  - trigger: numeric_state
    entity_id: sensor.manx_utilities_days_of_credit_left
    below: 2
actions:
  - action: notify.mobile_app_YOUR_PHONE
    data:
      title: Manx Utilities
      message: >-
        Credit is £{{ states('sensor.manx_utilities_credit_balance') }},
        about {{ states('sensor.manx_utilities_days_of_credit_left') }} days left.
        Time to top up.
mode: single
```

Stale data (the integration has stopped updating, or the meter data is old):

```yaml
alias: Manx Utilities problem
triggers:
  - trigger: template
    id: integration
    value_template: >-
      {{ now() - (states('sensor.manx_utilities_last_poll') | as_datetime(default=now())) > timedelta(hours=3) }}
  - trigger: template
    id: meter
    value_template: >-
      {{ now() - (states('sensor.manx_utilities_data_up_to') | as_datetime(default=now())) > timedelta(hours=12) }}
actions:
  - action: notify.mobile_app_YOUR_PHONE
    data:
      title: Manx Utilities
      message: >-
        {% if trigger.id == 'integration' %}The integration has not updated for 3 hours. Check Settings > Devices & services.
        {% else %}The meter data is over 12 hours old. Manx Utilities may have an upload problem.{% endif %}
mode: single
```

If your entity names have a prefix (for example from an area), adjust them to match.

## Troubleshooting

- **"Email or password was not accepted"**: check you can sign in to the Smart Living app with the same details.
- **Sensors unknown for a while after install**: they fill in after the first update, which can take a minute.
- **Something looks wrong**: Settings, System, Logs, filter for `manx_utilities`. For more detail add this to `configuration.yaml` and restart:

  ```yaml
  logger:
    logs:
      custom_components.manx_utilities: debug
  ```

  Each update then logs one summary line. It never logs your password or login token.

## Limits and honesty

- Developed and tested on one Isle of Man prepayment account. Credit-card (post-pay) accounts and homes with more than one meter should work in principle but have not been tested on a real account.
- It depends on an unofficial service. If Manx Utilities changes it, the integration may stop working until it is updated.
- Please use it gently: it makes a handful of requests every 15 minutes, and the history import pauses between requests.

## Development

```
pip install -r requirements_test.txt
pytest
```

The tests run the integration inside a real Home Assistant test instance against a simulated meter, so no account is needed.

## Licence

MIT, see `LICENSE`.
