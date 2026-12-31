"""Constants for the Duke Energy integration."""

from typing import Literal, NamedTuple

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import Platform, UnitOfEnergy, UnitOfVolume
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

DOMAIN = "duke_energy"

PLATFORMS = [Platform.SENSOR]


# The usage-graph values the supported service types use: a subset of what
# aiodukeenergy_co's get_energy_usage accepts. Left out: the MONTHLY interval
# and the YEAR and BILLINGCYCLE periods. The bill-cycle lookup passes MONTHLY
# and YEAR directly rather than through a service type; BILLINGCYCLE is unused.
type ReadingInterval = Literal["HOURLY", "DAILY"]
type GraphPeriod = Literal["DAY", "WEEK"]


class ServiceType(NamedTuple):
    """What the integration knows about one Duke service type."""

    interval: ReadingInterval  # one reading per hour or per day
    period: GraphPeriod  # the graph period Duke pairs with that interval
    # Usage unit, for the consumption statistic and the usage sensors; prices
    # are entered per this unit ("$/kWh", "$/CCF").
    unit: str
    unit_class: str  # the consumption statistic's recorder unit class
    device_class: SensorDeviceClass  # the usage sensors' device class
    # The usage sensors' suggested unit. Gas suggests CCF, keeping Duke's
    # unit rather than letting HA convert it for the unit system.
    suggested_unit: str | None


# Per-service-type facts, looked up only here. Electric is read hourly and gas
# daily; the interval decides both how history is requested and how each
# reading is priced. A meter type is supported exactly when it has an entry.
SERVICE_TYPES: dict[str, ServiceType] = {
    "ELECTRIC": ServiceType(
        interval="HOURLY",
        period="DAY",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
        device_class=SensorDeviceClass.ENERGY,
        suggested_unit=None,
    ),
    "GAS": ServiceType(
        interval="DAILY",
        period="WEEK",
        unit=UnitOfVolume.CENTUM_CUBIC_FEET,
        unit_class=VolumeConverter.UNIT_CLASS,
        device_class=SensorDeviceClass.GAS,
        suggested_unit=UnitOfVolume.CENTUM_CUBIC_FEET,
    ),
}

# Update-phase values surfaced by the account Status sensor (see sensor.py).
# "recording" means statistics are queued but the recorder has not committed
# them yet, so they are not visible to the energy dashboard until "complete".
STATUS_FETCHING = "fetching"
STATUS_RECORDING = "recording"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_OPTIONS = [STATUS_FETCHING, STATUS_RECORDING, STATUS_COMPLETE, STATUS_FAILED]

# Poll schedule: two chosen times, stored in entry.options["poll_times"] as
# sorted "HH:MM" strings in Eastern time (see coordinator.parse_poll_times),
# then FINAL_POLL_TIME, which can't be changed and catches a late upload.
# Choices end 2 hours before it. Each day all three move by the same random
# offset of up to 1 hour either way, so polls land between 05:00 and 23:00
# ET. Absent means the default.
POLL_TIME_CHOICES = tuple(f"{hour:02d}:00" for hour in range(6, 21))
DEFAULT_POLL_TIMES = ("09:00", "14:00")
FINAL_POLL_TIME = "22:00"

# Auth0 OAuth2 configuration for Duke Energy
OAUTH2_AUTHORIZE = "https://login.duke-energy.com/authorize"
OAUTH2_TOKEN = "https://login.duke-energy.com/oauth/token"  # noqa: S105
OAUTH2_CLIENT_ID = "PitoKqxMh8thrFF8rRlYGrAs3LbSD2dj"

# Scopes required for Duke Energy API access
OAUTH2_SCOPES = ["openid", "profile", "email", "offline_access"]

# Auth0 client identifier (base64 encoded client info for mobile app)
AUTH0_CLIENT = "eyJuYW1lIjoiQXV0aDAuc3dpZnQiLCJlbnYiOnsiaU9TIjoiMjcuMCIsInN3aWZ0IjoiNi54In0sInZlcnNpb24iOiIyLjE5LjAifQ"  # noqa: E501

# Mobile app redirect URI - required by Duke Energy Auth0 config
MOBILE_REDIRECT_URI = "https://login.duke-energy.com/ios/com.duke-energy.app/callback"
