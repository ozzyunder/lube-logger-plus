package com.fuelwise.app

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject
import java.security.SecureRandom

/** A Bluetooth device the app knows: a car's head unit (starts trips) or an OBD2 adapter. */
data class Device(
    val address: String,
    val name: String,
    val role: String,          // "car" | "obd"
    val vehicleId: Int,
    val ble: Boolean = false,  // OBD adapter speaks Bluetooth LE (else classic SPP)
) {
    fun json(): JSONObject = JSONObject().put("address", address).put("name", name).put("role", role)
        .put("vehicle", vehicleId).put("ble", ble)

    companion object {
        fun from(o: JSONObject) = Device(o.getString("address"), o.optString("name"), o.getString("role"),
            o.getInt("vehicle"), o.optBoolean("ble"))
    }
}

/** Vehicle as the Fuelwise server describes it, plus phone-side OBD options. */
data class Vehicle(
    val id: Int, val name: String, val diesel: Boolean, val tankLitres: Double?,
    val fuelCommand: String = "",   // optional custom fuel-level request, e.g. "ATSH7C0;2129"
    val fuelFormula: String = "",   // e.g. "A*0.5" (bytes after the reply header are A, B, C, D)
    val fuelUnit: String = "%",     // what the formula gives: % or L
)

class Prefs(ctx: Context) {
    private val p: SharedPreferences = ctx.getSharedPreferences("fuelwise", Context.MODE_PRIVATE)

    var server: String
        get() = p.getString("server", "") ?: ""
        set(v) = p.edit().putString("server", v.trim().trimEnd('/')).apply()
    var key: String
        get() = p.getString("key", "") ?: ""
        set(v) = p.edit().putString("key", v.trim()).apply()
    var lubelogger: String        // LubeLogger's address (from the server, can be overridden)
        get() = p.getString("lubelogger", "") ?: ""
        set(v) = p.edit().putString("lubelogger", v.trim().trimEnd('/')).apply()
    var tab: Int
        get() = p.getInt("tab", 0)
        set(v) = p.edit().putInt("tab", v).apply()
    var watch: Boolean            // keep a small "waiting for car" service running (most reliable)
        get() = p.getBoolean("watch", true)
        set(v) = p.edit().putBoolean("watch", v).apply()
    var endGraceSec: Int          // keep logging this long after the car disconnects (stops, fuel)
        get() = p.getInt("grace", 180)
        set(v) = p.edit().putInt("grace", v).apply()

    val deviceId: String
        get() = p.getString("device_id", null) ?: run {
            val b = ByteArray(8).also { SecureRandom().nextBytes(it) }
            val id = "android-" + b.joinToString("") { "%02x".format(it) }
            p.edit().putString("device_id", id).apply()
            id
        }

    var devices: List<Device>
        get() = try {
            val a = JSONArray(p.getString("devices", "[]"))
            (0 until a.length()).map { Device.from(a.getJSONObject(it)) }
        } catch (e: Exception) { emptyList() }
        set(v) = p.edit().putString("devices", JSONArray(v.map { it.json() }).toString()).apply()

    fun device(address: String, role: String? = null) =
        devices.firstOrNull { it.address.equals(address, true) && (role == null || it.role == role) }

    fun obdFor(vehicleId: Int) = devices.firstOrNull { it.role == "obd" && it.vehicleId == vehicleId }

    fun setDevice(d: Device?, address: String, role: String) {
        val rest = devices.filterNot { it.address.equals(address, true) && it.role == role }
        devices = if (d == null) rest else rest + d
    }

    var vehicles: List<Vehicle>
        get() = try {
            val a = JSONArray(p.getString("vehicles", "[]"))
            (0 until a.length()).map {
                val o = a.getJSONObject(it)
                Vehicle(o.getInt("id"), o.optString("name"), o.optBoolean("diesel"),
                    if (o.isNull("tank_litres")) null else o.optDouble("tank_litres"),
                    o.optString("fuel_cmd"), o.optString("fuel_formula"), o.optString("fuel_unit", "%"))
            }
        } catch (e: Exception) { emptyList() }
        set(v) = p.edit().putString("vehicles", JSONArray(v.map {
            JSONObject().put("id", it.id).put("name", it.name).put("diesel", it.diesel)
                .put("tank_litres", it.tankLitres ?: JSONObject.NULL).put("fuel_cmd", it.fuelCommand)
                .put("fuel_formula", it.fuelFormula).put("fuel_unit", it.fuelUnit)
        }).toString()).apply()

    fun vehicle(id: Int) = vehicles.firstOrNull { it.id == id }

    var lastStatus: String
        get() = p.getString("status", "") ?: ""
        set(v) = p.edit().putString("status", v).apply()
}
