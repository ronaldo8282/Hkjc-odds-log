# hkjc-odds-log

Scheduled fetcher for public HKJC football odds (HDC, HAD, HHA, HIL) for the
five major European leagues plus UCL/UEL. Runs on GitHub Actions (public repo,
free minutes) and appends each snapshot to a private Google Sheet
(`HKJC_Odds_History` tab) using a service-account key stored as the
`GOOGLE_SERVICE_ACCOUNT_JSON` Actions secret.

Schedule (HKT): Sat/Sun nights 18:00-04:00 hourly; Mon-Fri 00:00, 03:00, 18:00.

Odds data is public HKJC data from its unofficial GraphQL endpoint; no
personal or betting data is stored in this repo. The target Sheet is private
and only the service account named in the secret can write to it.
