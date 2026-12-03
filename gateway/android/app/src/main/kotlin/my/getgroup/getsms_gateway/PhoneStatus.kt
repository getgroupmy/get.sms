package my.getgroup.getsms_gateway

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Build
import android.telephony.SubscriptionManager
import android.telephony.TelephonyCallback
import android.telephony.TelephonyDisplayInfo
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat

/**
 * What the admin page shows about this phone, sent with each heartbeat: battery level and whether
 * it is charging, the mobile network (carrier, 2G…5G, signal 0–4 and dBm) of the SIM that sends
 * SMS, and how the phone reaches the internet. Every part is optional: what Android does not tell
 * (or a permission keeps back) is left out.
 */
object PhoneStatus {
    // LTE with a 5G layer (5G NSA) reports LTE as its network type; Android says so only through
    // display info, which arrives by callback (Android 12+). The last one is kept here.
    @Volatile private var override: Int = TelephonyDisplayInfo.OVERRIDE_NETWORK_TYPE_NONE
    @Volatile private var listening = false

    fun read(ctx: Context): Map<String, Any?> {
        val out = HashMap<String, Any?>()
        try {
            val bm = ctx.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
            val level = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
            if (level in 0..100) out["battery"] = level
            out["charging"] = bm.isCharging
        } catch (_: Exception) {
        }
        try {
            var tm = ctx.getSystemService(TelephonyManager::class.java)
            val sub = SubscriptionManager.getDefaultSmsSubscriptionId()
            if (sub != SubscriptionManager.INVALID_SUBSCRIPTION_ID) tm = tm.createForSubscriptionId(sub)
            tm.networkOperatorName?.trim()?.takeIf { it.isNotEmpty() }?.let { out["operator"] = it.take(40) }
            if (Build.VERSION.SDK_INT >= 28) {
                tm.signalStrength?.let { s ->
                    out["signal_level"] = s.level
                    s.cellSignalStrengths.firstOrNull()?.dbm
                        ?.takeIf { it in -150..-20 }?.let { out["signal_dbm"] = it }
                }
            }
            if (canReadPhoneState(ctx)) {
                listen(ctx, tm)
                networkType(tm.dataNetworkType)?.let { out["network_type"] = it }
            }
        } catch (_: Exception) { // SecurityException, or no telephony
        }
        try {
            val cm = ctx.getSystemService(ConnectivityManager::class.java)
            val caps = cm.getNetworkCapabilities(cm.activeNetwork)
            out["internet"] = when {
                caps == null -> "none"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "mobile"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
                else -> "other"
            }
        } catch (_: Exception) {
        }
        return out
    }

    private fun canReadPhoneState(ctx: Context) =
        ContextCompat.checkSelfPermission(ctx, Manifest.permission.READ_PHONE_STATE) == PackageManager.PERMISSION_GRANTED

    private fun networkType(t: Int): String? {
        if (override == TelephonyDisplayInfo.OVERRIDE_NETWORK_TYPE_NR_NSA ||
            override == TelephonyDisplayInfo.OVERRIDE_NETWORK_TYPE_NR_ADVANCED
        ) return "5G"
        return when (t) {
            TelephonyManager.NETWORK_TYPE_NR -> "5G"
            TelephonyManager.NETWORK_TYPE_LTE -> "4G"
            TelephonyManager.NETWORK_TYPE_IWLAN -> "Wi-Fi calling"
            TelephonyManager.NETWORK_TYPE_UMTS, TelephonyManager.NETWORK_TYPE_HSDPA,
            TelephonyManager.NETWORK_TYPE_HSUPA, TelephonyManager.NETWORK_TYPE_HSPA,
            TelephonyManager.NETWORK_TYPE_HSPAP, TelephonyManager.NETWORK_TYPE_TD_SCDMA,
            TelephonyManager.NETWORK_TYPE_EVDO_0, TelephonyManager.NETWORK_TYPE_EVDO_A,
            TelephonyManager.NETWORK_TYPE_EVDO_B, TelephonyManager.NETWORK_TYPE_EHRPD -> "3G"
            TelephonyManager.NETWORK_TYPE_GPRS, TelephonyManager.NETWORK_TYPE_EDGE,
            TelephonyManager.NETWORK_TYPE_CDMA, TelephonyManager.NETWORK_TYPE_1xRTT,
            TelephonyManager.NETWORK_TYPE_IDEN, TelephonyManager.NETWORK_TYPE_GSM -> "2G"
            TelephonyManager.NETWORK_TYPE_UNKNOWN -> null
            else -> null
        }
    }

    private fun listen(ctx: Context, tm: TelephonyManager) {
        if (listening || Build.VERSION.SDK_INT < 31) return
        listening = true
        try {
            tm.registerTelephonyCallback(
                ContextCompat.getMainExecutor(ctx),
                object : TelephonyCallback(), TelephonyCallback.DisplayInfoListener {
                    override fun onDisplayInfoChanged(info: TelephonyDisplayInfo) {
                        override = info.overrideNetworkType
                    }
                },
            )
        } catch (_: Exception) {
            listening = false
        }
    }
}
