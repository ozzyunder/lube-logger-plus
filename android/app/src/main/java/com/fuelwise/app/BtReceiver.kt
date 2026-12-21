package com.fuelwise.app

import android.annotation.SuppressLint
import android.bluetooth.BluetoothDevice
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build

/** Bluetooth connect/disconnect: start or wind down a trip for a known car; offer to set up a new one. */
class BtReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        if (intent.action == BluetoothDevice.ACTION_ACL_CONNECTED || intent.action == BluetoothDevice.ACTION_ACL_DISCONNECTED) handle(ctx, intent)
    }

    companion object {
        private val recent = mutableMapOf<String, Long>()     // manifest + in-service receivers both fire

        @SuppressLint("MissingPermission")
        fun handle(ctx: Context, intent: Intent) {
            val dev: BluetoothDevice = (if (Build.VERSION.SDK_INT >= 33)
                intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE, BluetoothDevice::class.java)
            else @Suppress("DEPRECATION") intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE)) ?: return
            val key = "${intent.action}|${dev.address}"
            synchronized(recent) {
                val now = System.currentTimeMillis()
                if (now - (recent[key] ?: 0) < 3000) return
                recent[key] = now
            }
            val prefs = Prefs(ctx)
            val car = prefs.device(dev.address, "car")
            when (intent.action) {
                BluetoothDevice.ACTION_ACL_CONNECTED -> {
                    if (car != null) {
                        TripService.send(ctx, TripService.START) {
                            putExtra("vehicle", car.vehicleId); putExtra("car", car.name); putExtra("address", car.address)
                        }
                    } else if (TripService.isCarClass(dev) && prefs.device(dev.address) == null) {
                        val name = try { dev.name } catch (e: SecurityException) { null } ?: dev.address
                        Notes.alert(ctx, "New car: $name", "Tap to choose which vehicle this is, so trips log automatically.",
                            Intent(ctx, MainActivity::class.java).putExtra("new_car", dev.address), id = 8)
                    }
                }
                BluetoothDevice.ACTION_ACL_DISCONNECTED -> if (car != null && TripService.state == "trip") {
                    TripService.send(ctx, TripService.CAR_GONE) { putExtra("address", car.address) }
                }
            }
        }
    }
}

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED && intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        val p = Prefs(ctx)
        if (p.watch && p.devices.any { it.role == "car" }) TripService.send(ctx, TripService.WATCH)
        if (Queue.pending(ctx) > 0) Queue.schedule(ctx)
    }
}
