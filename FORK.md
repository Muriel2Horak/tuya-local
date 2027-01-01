# Tuya Local meter fork

## Release model

- Track published releases of `make-all/tuya-local`. Start from `2026.12.2`.
- Use `stable` as the default branch. Keep `main` out of the deployment path.
- Review upstream daily at 05:23 UTC or run **Review Tuya Local releases** manually. Propose a release via an immutable `upstream/<tag>` branch and a pull request into this fork only. Recheck open proposals. Respect closed proposals.
- Test the merged tree with read-only permissions. Review all changes, including workflow and device definition changes. Keep the release commit in history with a merge commit. Resolve conflicts on a separate integration branch.
- Deploy independently from a reviewed commit. No automatic deployment or access to Home Assistant from Actions. Do not mix in-place upgrades from other sources.
- Back up the installed component and selection. Check config entries, registry identities and recorder history before and after the install. Keep the existing domain and entries. Never remove and re-add devices to upgrade.
- Replace only the component files that differ. Verify configuration before loading. Retain the previous code for rollback.

## Optional electrical measurements

- Default to stock behavior. Store the opt-in list in `tuya_local_meter.json` in the HA configuration directory outside this repository. Use private values only on the HA host.
- Example with placeholders, inert until both identifiers match a supported power sensor.

```json
[
  {
    "sensor": "sensor.example_power",
    "device": "example_registry_device_id",
    "slot": 0,
    "generation": 1,
    "until": 0
  }
]
```

- Match power DP 19 and the HA registry device ID. Limit the list to eight devices. Use distinct slots 0 through 7 to stagger reads.
- Select only direct devices with persistent connections matching the profile and protocol in `fast_meter.PROFILES`. Exclude children and poll-only devices.
- Use an expiry in Unix seconds for trials. Use zero only for meters that passed testing. Increment the positive generation to retry an enrollment. Remove entries to revert to ordinary reads. Reload the list every eight seconds.
- Request current, power and voltage on a three-second schedule inside the existing connection lock. Never switch the relay. Reject incomplete samples. The device may refresh its own measurements less often.
- Fall back to the original polling path on error. Pause trials after one failure. Retry persistent enrollments after two and four minutes. Suspend after three failures within one hour until re-enrollment or reload.
