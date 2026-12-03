# Changelog

## 1.4.1
- Repository restructured for the Indigo Plugin Store: the plugin bundle is now "The Gym Group.indigoPlugin". No code changes; the plugin ID (com.durosity.indigoplugin.thegymgroup) is unchanged, so existing devices carry on as before.

## 1.4.0
- Pick gyms by name from the full Gym Group list instead of entering UUIDs.
- New states: GymName, Postcode, OpeningStatus, OffPeakNow, MaxCapacity.
- Quieter logging, login backoff after failures, and rate-limit handling.
- Removed the Test Gym UUID action.

## 1.3.x
- Multiple accounts: each Gym Account device has its own login, and Additional Gym devices track other gyms through a linked account.

## 1.2.0
- First public release.
