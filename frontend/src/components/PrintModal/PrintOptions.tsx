import { useState } from 'react';
import { Settings, ChevronDown, ChevronUp, Flame } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type {
  PrintOptionsProps,
  PrintOptions as PrintOptionsType,
  PreheatOverride,
  CalibrationMode,
} from './types';
import {
  CALIBRATION_MODES,
  CALIBRATION_MODE_ACTIVE,
  CALIBRATION_MODE_INACTIVE,
} from '../../utils/calibrationMode';
import { MAX_CHAMBER_TEMP_C } from '../../utils/printer';

type OptionConfig = {
  key: keyof PrintOptionsType;
  label: string;
  desc: string;
  dualNozzleOnly?: boolean;
  /** Tri-state (off/on/auto) rather than a plain on/off pair. */
  tristate?: boolean;
};

// On/off options render as the same button pair, minus the "auto" choice.
const BOOLEAN_MODES = ['off', 'on'] as const;

/**
 * Print options toggle panel with collapsible UI.
 * Shows bed levelling, flow/vibration calibration, layer inspection, timelapse,
 * and (for two-nozzle printers and the H3C / P3C) nozzle offset calibration.
 */
export function PrintOptionsPanel({
  options,
  onChange,
  defaultExpanded = false,
  showDualNozzleOptions = false,
  canConfigureSpeed = false,
}: PrintOptionsProps) {
  const { t } = useTranslation();
  const [isExpanded, setIsExpanded] = useState(defaultExpanded);

  // Labels/descriptions reuse the settings.default* namespace — identical strings,
  // already translated across all locales. Only nozzle_offset_cali is new (#1682).
  const printOptionsConfig: OptionConfig[] = [
    { key: 'bed_levelling', label: t('settings.defaultBedLevelling'), desc: t('settings.defaultBedLevellingDesc'), tristate: true },
    { key: 'flow_cali', label: t('settings.defaultFlowCali'), desc: t('settings.defaultFlowCaliDesc'), tristate: true },
    { key: 'vibration_cali', label: t('settings.defaultVibrationCali'), desc: t('settings.defaultVibrationCaliDesc') },
    { key: 'layer_inspect', label: t('settings.defaultLayerInspect'), desc: t('settings.defaultLayerInspectDesc') },
    { key: 'timelapse', label: t('settings.defaultTimelapse'), desc: t('settings.defaultTimelapseDesc') },
    { key: 'nozzle_offset_cali', label: t('settings.defaultNozzleOffsetCali'), desc: t('settings.defaultNozzleOffsetCaliDesc'), dualNozzleOnly: true, tristate: true },
    // Post-print outcome confirmation (#1898) — same settings.default* reuse.
    { key: 'confirm_outcome', label: t('settings.defaultConfirmOutcome'), desc: t('settings.defaultConfirmOutcomeDesc') },
  ];

  const visibleOptions = printOptionsConfig.filter(o => !o.dualNozzleOnly || showDualNozzleOptions);

  const handleToggle = (key: keyof PrintOptionsType, value: boolean) => {
    onChange({ ...options, [key]: value });
  };

  const handleCalibrationMode = (key: keyof PrintOptionsType, mode: CalibrationMode) => {
    onChange({ ...options, [key]: mode });
  };

  const handlePreheatOverride = (next: PreheatOverride) => {
    onChange({
      ...options,
      preheat_override: next,
      // Clearing override→off also clears the chamber-target override so the
      // backend doesn't carry a stale value if the user re-enables later.
      ...(next === 'off' ? { preheat_chamber_target_override: null, preheat_chamber_mode_override: null } : {}),
    });
  };

  const handleChamberMode = (mode: 'heat' | 'cool' | 'off' | null) => {
    onChange({
      ...options,
      preheat_chamber_mode_override: mode,
      ...(mode === 'off' ? { preheat_chamber_target_override: 0 } : {}),
      ...(mode === null && options.preheat_chamber_target_override === 0
        ? { preheat_chamber_target_override: null }
        : {}),
    });
  };

  const handlePreheatTarget = (raw: string) => {
    if (raw === '') {
      onChange({ ...options, preheat_chamber_target_override: null });
      return;
    }
    const parsed = parseInt(raw, 10);
    if (Number.isNaN(parsed)) return;
    onChange({
      ...options,
      preheat_chamber_target_override: Math.max(0, Math.min(MAX_CHAMBER_TEMP_C, parsed)),
    });
  };

  return (
    <div className="mb-4">
      <button
        type="button"
        onClick={() => setIsExpanded(!isExpanded)}
        className="flex items-center gap-2 text-sm text-bambu-gray hover:text-white transition-colors w-full"
      >
        <Settings className="w-4 h-4" />
        <span>{t('queue.bulkEdit.printOptions')}</span>
        {isExpanded ? (
          <ChevronUp className="w-4 h-4 ml-auto" />
        ) : (
          <ChevronDown className="w-4 h-4 ml-auto" />
        )}
      </button>
      {isExpanded && (
        <div className="mt-2 bg-bambu-dark rounded-lg p-3 space-y-2">
          {visibleOptions.map(({ key, label, desc, tristate }) =>
            tristate ? (
              <div key={key} className="flex items-center justify-between gap-3">
                <div>
                  <span className="text-sm text-white">{label}</span>
                  <p className="text-xs text-bambu-gray">{desc}</p>
                </div>
                <div className="flex gap-1 shrink-0">
                  {CALIBRATION_MODES.map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => handleCalibrationMode(key, mode)}
                      className={`px-2.5 py-1 text-xs rounded transition-colors ${
                        options[key as 'bed_levelling'] === mode
                          ? CALIBRATION_MODE_ACTIVE[mode]
                          : CALIBRATION_MODE_INACTIVE
                      }`}
                    >
                      {t(`settings.calibrationMode_${mode}`)}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <div key={key} className="flex items-center justify-between gap-3">
                <div>
                  <span className="text-sm text-white">{label}</span>
                  <p className="text-xs text-bambu-gray">{desc}</p>
                </div>
                <div className="flex gap-1 shrink-0">
                  {BOOLEAN_MODES.map((mode) => {
                    const active = (options[key as 'vibration_cali'] ? 'on' : 'off') === mode;
                    return (
                      <button
                        key={mode}
                        type="button"
                        onClick={() => handleToggle(key, mode === 'on')}
                        className={`px-2.5 py-1 text-xs rounded transition-colors ${
                          active ? CALIBRATION_MODE_ACTIVE[mode] : CALIBRATION_MODE_INACTIVE
                        }`}
                      >
                        {t(`settings.calibrationMode_${mode}`)}
                      </button>
                    );
                  })}
                </div>
              </div>
            ),
          )}

          {canConfigureSpeed && (
            <div className="space-y-2 border-t border-bambu-dark-tertiary/60 pt-2">
              <label className="flex items-center gap-2 text-sm text-white">
                <input
                  type="checkbox"
                  checked={options.print_speed_mode != null}
                  onChange={(event) => onChange({
                    ...options,
                    print_speed_mode: event.target.checked ? 2 : null,
                    print_speed_after_layer: null,
                  })}
                />
                {t('queue.autoSpeed.title')}
              </label>
              {options.print_speed_mode != null && (
                <div className="flex flex-wrap gap-3">
                  <label className="grid gap-1 text-sm">
                    {t('printers.speed.title')}
                    <select
                      className="rounded bg-bambu-dark px-2 py-1"
                      value={options.print_speed_mode}
                      onChange={(event) => onChange({ ...options, print_speed_mode: Number(event.target.value) })}
                    >
                      {(['silent', 'standard', 'sport', 'ludicrous'] as const).map((speed, index) => (
                        <option key={speed} value={index + 1}>{t(`printers.speed.${speed}`)}</option>
                      ))}
                    </select>
                  </label>
                  <label className="grid gap-1 text-sm">
                    {t('queue.autoSpeed.afterLayer')}
                    <input
                      className="rounded bg-bambu-dark px-2 py-1"
                      type="number"
                      min={1}
                      max={2147483647}
                      step={1}
                      placeholder={t('queue.autoSpeed.atStart')}
                      value={options.print_speed_after_layer ?? ''}
                      onChange={(event) => onChange({
                        ...options,
                        print_speed_after_layer: event.target.value === '' ? null : event.target.valueAsNumber,
                      })}
                    />
                  </label>
                </div>
              )}
            </div>
          )}

          {/* Preheat / heat-soak per-item override (#1468). Defaults to
              'inherit' which means the global Settings → Workflow toggle
              decides. Forcing 'on' or 'off' overrides per-print; the chamber
              target override (optional °C input, visible when not 'off')
              bypasses the per-filament-type derivation. */}
          <div className="pt-2 mt-1 border-t border-bambu-dark-tertiary/60">
            <div className="flex items-center gap-2 mb-1.5">
              <Flame className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
              <span className="text-sm text-white">{t('settings.preheatTitle', 'Preheat & Heat Soak')}</span>
            </div>
            <p className="text-xs text-bambu-gray mb-2">
              {t('settings.preheatPerItemDesc', 'Heat the bed and chamber before this print starts. Defaults to the global and printer settings in Settings → Workflow.')}
            </p>
            <div className="flex gap-1.5 mb-2">
              {(['inherit', 'on', 'off'] as PreheatOverride[]).map((opt) => (
                <button
                  key={opt}
                  type="button"
                  onClick={() => handlePreheatOverride(opt)}
                  className={`flex-1 px-2 py-1.5 text-xs rounded transition-colors ${
                    options.preheat_override === opt
                      ? 'bg-bambu-green text-white'
                      : 'bg-bambu-dark-tertiary text-bambu-gray hover:text-white'
                  }`}
                >
                  {t(`settings.preheatOverride_${opt}`, opt === 'inherit' ? 'Inherit' : opt === 'on' ? 'On' : 'Off')}
                </button>
              ))}
            </div>
            {options.preheat_override !== 'off' && (
              <div className="mb-2">
                <label className="mb-1 block text-xs text-bambu-gray">
                  {t('externalChamberCooling.mode')}
                </label>
                <div className="grid grid-cols-4 gap-1">
                  {([
                    { value: null, label: t('settings.calibrationMode_auto') },
                    { value: 'heat' as const, label: t('externalChamberCooling.heat') },
                    { value: 'cool' as const, label: t('externalChamberCooling.cool') },
                    { value: 'off' as const, label: t('common.off') },
                  ]).map(({ value, label }) => (
                    <button
                      key={value ?? 'auto'}
                      type="button"
                      onClick={() => handleChamberMode(value)}
                      className={`rounded px-2 py-1.5 text-xs transition-colors ${
                        options.preheat_chamber_mode_override === value
                          ? 'bg-bambu-green text-white'
                          : 'bg-bambu-dark-tertiary text-bambu-gray hover:text-white'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>
            )}
            {options.preheat_override !== 'off' && options.preheat_chamber_mode_override !== 'off' && (
              <div className="flex items-center gap-2">
                <label className="text-xs text-bambu-gray flex-1">
                  {t('settings.preheatTargetOverride', 'Chamber target override (°C, blank = filament default)')}
                </label>
                <input
                  type="number"
                  min={options.preheat_chamber_mode_override === 'cool' ? 20 : 0}
                  max={MAX_CHAMBER_TEMP_C}
                  step={1}
                  value={options.preheat_chamber_target_override ?? ''}
                  onChange={(e) => handlePreheatTarget(e.target.value)}
                  placeholder="—"
                  className="w-16 px-2 py-1 bg-bambu-dark-tertiary border border-bambu-dark-tertiary rounded text-white text-xs text-right focus:outline-none focus:border-bambu-green"
                />
              </div>
            )}
            {/* A typed 0 and a derived 0 do different things (#3041): the
                first is a request for a bed-only preheat and still runs the
                soak, the second means no material here wants a chamber and
                skips the stage. Nothing in the field said so, and a user
                reaching for 0 to switch preheat off got the delay instead. */}
            {options.preheat_override !== 'off' && (
              <p className="text-[11px] text-bambu-gray mt-1">
                {t('settings.preheatTargetOverrideHelp', '0 heats the bed and runs the soak without the chamber. Leave blank and a print with no chamber requirement skips preheat entirely.')}
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
