# Shopping List

A BlackDiamondHub app for the family's [OurGroceries](https://www.ourgroceries.com/)
lists: see a list in aisle order, cross items off, add with autocomplete,
move items between lists, and ask the assistant to add or read items.

**Admin only.** The tile, the page and the voice tools are for signed-in
family admins. Guests and signed-out screens see a sign-in panel, and the
hub never offers the voice tools to their assistant sessions.

## Setup

1. Install the app from the catalog (Settings → Apps).
2. Settings → Shopping List: enter the OurGroceries email and password.
   The password goes to the hub's vault and is never shown again.
3. Settings → Shopping List → Lists on this hub: choose which lists this hub
   shows and the primary list (opens first, gets voice requests). Lists are
   stored by OurGroceries id, so renames carry through.

## How it talks to OurGroceries

- Uses the `ourgroceries` library (unofficial web API). The app runs with
  outbound network only; the library's aiohttp sessions are switched to
  `trust_env=True` so they use the supervisor's egress proxy.
- Reads are cached (lists 20 s, each list per `versionId`, categories 1 h,
  master list 6 h). While OurGroceries is down the last list stays on screen,
  marked "Not updating", and changes are paused.
- Writes are never retried automatically; a timeout is reported as "may not
  have saved". Reads retry once with a fresh sign-in.
- A crossed-off item is one with `crossedOffAt` (the `crossedOff` flag is
  always false). There is no move call: a move adds to the target with the
  same category, then deletes from the source. If the delete fails the page
  says the item is on both lists and offers to retry the delete.

## Develop and test

Build and test on the shared Linux builder, not a hub or a laptop.

```sh
python -m pip install "bdh-sdk[runtime] @ git+https://github.com/blackdiamondhub/bdh-sdk@v0.66.0b2"
python -m pip install -e .
python -m django test groceries --settings=tests_settings -v 2
python -m bdh_sdk.lint .
```

Tests use an in-memory OurGroceries (`groceries/tests/tests.py`, invented
data only); never point tests or CI at a real account. App CI also runs them
inside the real hub, including the check that guests never see the tools.

## Release

Beta first: `0.1.0b1`. After the release workflow succeeds on `main`, build
the catalog entry:

```sh
gh workflow run build.yml -R blackdiamondhub/bdh-app-catalog -f apps=groceries
```

Install the beta on the Mercer Island hub, then Sun Peaks; promote the same
catalog entry with the catalog's `promote.yml` once tested.
