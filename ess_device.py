
from typing import TYPE_CHECKING
from aiovelib.client import Service as ObservableService
from constants import SYSTEM_SERVICE
from globals import C_BATTERY_CHARGE_LIMIT, C_GRID_EXPORT_LIMIT, C_GRID_IMPORT_LIMIT, ErrorCode, Restrictions
from helper import AioMonitor

#avoid circlular import during runtime.
if TYPE_CHECKING:
	from dynamicess import DynamicEss

class EssDevice(object):
	def __init__(self, dynamic_ess:'DynamicEss', monitor:AioMonitor, service:ObservableService):
		self._dynamic_ess:'DynamicEss' = dynamic_ess
		self._aiomonitor:AioMonitor = monitor
		self.service:ObservableService = service

	@property
	def connected(self):
		return self.service.get_value("/Connected") == 1

	@property
	def device_instance(self):
		""" Returns the DeviceInstance of this device. """
		return self.service.get_value("/DeviceInstance")

	@property
	def available(self):
		return False

	@property
	def has_ess_assistant(self):
		return False

	@property
	def effective_grid_export_limit(self) -> float:
		""" Grid export limit in W (positive). Devices with own limits return min(own limit, super()). """
		return C_GRID_EXPORT_LIMIT.current_value * 1000.0

	@property
	def effective_grid_import_limit(self) -> float:
		""" Grid import limit in W (positive). Devices with own limits return min(own limit, super()). """
		return C_GRID_IMPORT_LIMIT.current_value * 1000.0

	def check_conditions(self) -> ErrorCode:
		""" Check that the conditions are right to use this device. If not,
		    return a non-zero error code. """
		return ErrorCode.NO_ERROR

	def charge(self, flags, restrictions:Restrictions, rate, allow_feedin) -> float:
		raise NotImplementedError("charge")

	def discharge(self, flags, restrictions:Restrictions, rate, allow_feedin) -> float:
		raise NotImplementedError("discharge")

	def idle(self, allow_feedin) -> float:
		raise NotImplementedError("idle")

	def self_consume(self, restrictions:Restrictions, allow_feedin):
		raise NotImplementedError("self_consume")

	def deactivate(self):
		raise NotImplementedError("deactivate")

	def _can_fast_charge(self, restrictions:Restrictions) -> bool:
		""" Fast charge runs the charger at its maximum from grid. That needs grid2bat to be allowed, and the battery
			must not be able to take more than the configured charge limit, so the limit is obeyed implicitly. """
		if Restrictions.GRID2BAT in restrictions:
			return False

		# Unknown capability: just go for it (legacy behaviour).
		capability = self._dynamic_ess.get_charge_power_capability()
		if capability is None:
			return True

		# The capability is dc (ccl * cvl), the limit is on the AC side, so its dc equivalent is limit * eff.
		return capability <= C_BATTERY_CHARGE_LIMIT.current_value * 1000.0 * self._dynamic_ess.oneway_efficiency

	def _calculate_ac_setpoint(self, rate:float, allow_feedin:'bool | None') -> float:
		"""
			Translates a desired dc battery rate into a grid setpoint.
		"""
		eff = self._dynamic_ess.oneway_efficiency

		# Efficiency depends on the direction of the flow: the part dcpv can't cover comes from AC through
		# the charger (divide), dcpv surplus beyond the rate leaves through the inverter (multiply).
		# This also covers a rate below dcpv and discharging, which then exports the surplus.
		# The final grid setpoint also includes AC-PV and consumption, so it can still be positive.
		setpoint = max(rate - self.pvpower, 0) / eff \
				 + min(rate - self.pvpower, 0) * eff \
				 - self.acpv \
				 + self.consumption

		# If feedin is restricted, the setpoint is not allowed to be negative.
		# This needs to be checked for charge cases as well, because a low charge rate may cause feedin.
		if not allow_feedin:
			setpoint = max(0, setpoint)

		# Stay within the configured grid bounds.
		if setpoint < 0:
			setpoint = max(setpoint, -self.effective_grid_export_limit)
		elif setpoint > 0:
			setpoint = min(setpoint, self.effective_grid_import_limit)

		return setpoint

	@property
	def acpv(self):
		return (self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnGrid/L1/Power') or 0) + \
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnGrid/L2/Power') or 0) + \
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnGrid/L3/Power') or 0) + \
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnOutput/L1/Power') or 0) + \
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnOutput/L2/Power') or 0) + \
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/PvOnOutput/L3/Power') or 0)

	@property
	def pvpower(self):
		return self._aiomonitor.get_value(SYSTEM_SERVICE, '/Dc/Pv/Power') or 0

	@property
	def external_pvpower(self):
		power = 0
		for service in self._dynamic_ess._external_solarcharger_services:
			power += self._aiomonitor.get_value(service, '/Yield/Power') or 0
		return power

	@property
	def consumption(self):
		return max(0, (self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/Consumption/L1/Power') or 0) +
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/Consumption/L2/Power') or 0) +
			(self._aiomonitor.get_value(SYSTEM_SERVICE, '/Ac/Consumption/L3/Power') or 0))
