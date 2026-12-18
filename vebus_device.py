
from ess_device import EssDevice
from constants import SETTINGS_SERVICE, SYSTEM_SERVICE, HUB4_SERVICE
from globals import C_BATTERY_CHARGE_LIMIT, C_BATTERY_DISCHARGE_LIMIT, ErrorCode, Restrictions, Flags

class VebusDevice(EssDevice):
	@property
	def has_ess_assistant(self):
		return self.service.get_value('/Hub4/AssistantId') == 5

	@property
	def available(self):
		return self.has_ess_assistant

	@property
	def hub4mode(self):
		return self._aiomonitor.get_value(SETTINGS_SERVICE, '/Settings/CGwacs/Hub4Mode')

	@property
	def effective_grid_export_limit(self) -> float:
		local_feedin_limit = self._aiomonitor.get_value(SETTINGS_SERVICE, '/Settings/CGwacs/MaxFeedInPower')

		# -1 (or unknown) means no local limit configured.
		if local_feedin_limit is None or local_feedin_limit < 0:
			return super().effective_grid_export_limit

		return min(local_feedin_limit, super().effective_grid_export_limit)

	@property
	def minsoc(self):
		# The BatteryLife delegate puts the active soc limit here.
		return self._aiomonitor.get_value(SYSTEM_SERVICE, '/Control/ActiveSocLimit')

	def check_conditions(self) -> ErrorCode:
		# Can't do anything unless we have a minsoc, and the ESS assistant
		if not self.has_ess_assistant:
			return ErrorCode.NO_ESS

		# In Keep-Charged mode or external control, no point in doing anything
		# BatteryLifeState.KeepCharged is not supported (nothing to do)
		#FIXME: Raise a Info-Level notification, so users remember to switch back.
		if self._aiomonitor.get_value(SYSTEM_SERVICE, '/Control/EssState') == 9 or self.hub4mode == 3:
			return ErrorCode.ESS_MODE

		# KeepCharged will also set minsoc to none - so this check should come after, else the minsoc
		# error will always dominate.
		if self.minsoc is None:
			return ErrorCode.SOC_LOW

		return ErrorCode.NO_ERROR

	def charge(self, flags, restrictions:Restrictions, rate, allow_feedin):
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/FeedInExcess', 0 if allow_feedin is None else 2 if allow_feedin else 1) # None: follow system setup
		batteryimport = Restrictions.GRID2BAT not in restrictions
		eff = self._dynamic_ess.oneway_efficiency

		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', -1.0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxChargePower', -1)

		if Flags.FASTCHARGE in flags and self._can_fast_charge(restrictions):
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', None)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', None)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 1)
		else:
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 0)

			# if fast charge is requested, but not possible, use the configured battery charge limit as charge rate.
			# this way the limit is obeyed, but the desired "maximum charge" is achieved.
			# The limit is on the AC side, so the matching dc rate is limit * eff, the same cap the scheduler applies.
			if Flags.FASTCHARGE in flags:
				rate = C_BATTERY_CHARGE_LIMIT.current_value * 1000.0 * eff

			# With a grid2bat restriction, only solar may charge the battery. Consumption may still be drawn from grid.
			# acpv has to pass the charger, so it counts with efficiency.
			if not batteryimport:
				rate = min(rate, self.pvpower + self.acpv * eff)

			# hub4 only takes positive values: grid import goes to Setpoint, grid export to DischargeSetpoint.
			setpoint = self._calculate_ac_setpoint(rate, allow_feedin)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', setpoint if setpoint >= 0 else None)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', -setpoint if setpoint < 0 else None)

	def discharge(self, flags, restrictions:Restrictions, rate, allow_feedin):
		rate = rate * -1 # comes in positive, the setpoint calculation expects discharging as negative rate.
		batteryexport = not (Restrictions.BAT2GRID in restrictions)
		eff = self._dynamic_ess.oneway_efficiency

		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/FeedInExcess', 0 if allow_feedin is None else 2 if allow_feedin else 1) # None: follow system setup
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxChargePower', -1.0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', -1.0)

		# Fast discharge uses the configured battery discharge limit. It is on the AC side,
		# so the matching dc rate is limit / eff, the same cap the scheduler applies.
		if Flags.FASTCHARGE in flags:
			rate = C_BATTERY_DISCHARGE_LIMIT.current_value * -1000.0 / eff

		# With a bat2grid restriction, the battery may only cover consumption. Solar may still be exported.
		if not batteryexport:
			rate = max(rate, -self.consumption / eff)

		# hub4 only takes positive values: grid import goes to Setpoint, grid export to DischargeSetpoint.
		setpoint = self._calculate_ac_setpoint(rate, allow_feedin)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', setpoint if setpoint >= 0 else None)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', -setpoint if setpoint < 0 else None)


	def idle(self, allow_feedin):
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/FeedInExcess', 0 if allow_feedin is None else 2 if allow_feedin else 1) # None: follow system setup
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxChargePower', -1.0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 0)

		if allow_feedin:
			# This keeps battery idle by not allowing more power to be taken
			# from the DC bus than what DC-coupled PV provides.
			mdp = max(1.0, self.pvpower) # 1.0 to allow selling overvoltage
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', mdp)
			# Export as much as allowed, the DC bus limit above keeps the battery out of it.
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', None)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', self.effective_grid_export_limit)
		else:
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', 0) # Normal ESS
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', None)
			self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', max(1.0, self.pvpower))

		return None

	def self_consume(self, restrictions:Restrictions, allow_feedin):
		batteryimport = not (Restrictions.GRID2BAT in restrictions)

		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/FeedInExcess', 0 if allow_feedin is None else 2 if allow_feedin else 1) # None: follow system setup

		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', None) # Normal ESS
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', None)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 0)

		# If importing into battery is allowed, then no restriction, let the
		# setpoint determine that. If disallowed, then only AC-coupled PV may
		# be imported into battery.
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxChargePower', -1.0 if batteryimport else max(self.acpv, 50))

		# Don't limit the MaxDischargePower. If a User opts to select a negative setpoint
		# Same behaviour as regular ESS should apply, despite a bat2grid limitation. (possible)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', -1.0)

	def deactivate(self):
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/Setpoint', None)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/DischargeSetpoint', None)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/ForceCharge', 0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxDischargePower', -1.0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/MaxChargePower', -1.0)
		self._aiomonitor.set_value_async(HUB4_SERVICE, '/Overrides/FeedInExcess', 0)
