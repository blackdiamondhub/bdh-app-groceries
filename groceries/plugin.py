from bdh_sdk import ADMIN_ONLY, PluginSpec, Setting, SettingsPage, Tile
from bdh_sdk.plugins import LIFECYCLE_ON_DEMAND, NETWORK_OUTBOUND, SECRET, STR

spec = PluginSpec(
    id="groceries",
    app="groceries",
    urls="groceries.urls",
    tiles=(
        # Admin only: guests and signed-out screens never see the tile, and the
        # hub then offers none of the app's voice tools to their sessions.
        Tile("Shopping List", "groceries_index", "groceries/hub/icon.svg",
             section="lodge", modes=ADMIN_ONLY, subtitle="OurGroceries lists"),
    ),
    status="groceries.homepage.status",
    tools="groceries.assistant.tools",
    run_tool="groceries.assistant.run_tool",
    settings=(
        Setting("email", "OurGroceries email", type=STR, default="",
                help="The email you sign in to OurGroceries with."),
        Setting("password", "OurGroceries password", type=SECRET,
                help="After saving, open Lists on this hub (below) to check that OurGroceries "
                     "accepted the sign-in and to choose the lists."),
    ),
    settings_pages=(
        SettingsPage("Lists on this hub", "groceries_settings", icon="fas fa-list-check",
                     subtitle="Which OurGroceries lists show here, and which one is primary"),
    ),
    api_version=2,
    # OurGroceries' cloud, through the supervisor's egress proxy.
    network=NETWORK_OUTBOUND,
    # Nothing runs in the background: the page, the tile and voice ask when needed.
    lifecycle=LIFECYCLE_ON_DEMAND,
    # The master list (~4,000 items) and a few lists are cached in memory.
    memory_mb=128,
)
