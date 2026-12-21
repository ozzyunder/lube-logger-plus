package com.fuelwise.app

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothProfile
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.os.Build
import java.io.InputStream
import java.io.OutputStream
import java.util.UUID
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** A byte pipe to an ELM327 adapter: send a command, read until the '>' prompt. */
interface ObdLink {
    fun send(cmd: String, timeoutMs: Long = 2000): String
    fun close()
}

private val SPP = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB")
private val CCCD = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")

/** Classic Bluetooth (most cheap ELM327 dongles, Veepeak Mini/OBDCheck classic). Must be paired. */
@SuppressLint("MissingPermission")
class SppLink private constructor(private val sock: BluetoothSocket) : ObdLink {
    private val ins: InputStream = sock.inputStream
    private val out: OutputStream = sock.outputStream

    override fun send(cmd: String, timeoutMs: Long): String {
        while (ins.available() > 0) ins.read()                 // drop anything stale
        out.write((cmd + "\r").toByteArray()); out.flush()
        val sb = StringBuilder()
        val end = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < end) {
            if (ins.available() > 0) {
                val c = ins.read().toChar()
                if (c == '>') return sb.toString()
                sb.append(c)
            } else Thread.sleep(10)
        }
        return sb.toString()
    }

    override fun close() { try { sock.close() } catch (_: Exception) {} }

    companion object {
        fun open(ad: BluetoothAdapter, address: String): SppLink {
            val dev = ad.getRemoteDevice(address)
            ad.cancelDiscovery()
            val s = try {
                dev.createRfcommSocketToServiceRecord(SPP).also { it.connect() }
            } catch (e: Exception) {
                dev.createInsecureRfcommSocketToServiceRecord(SPP).also { it.connect() }
            }
            return SppLink(s)
        }
    }
}

/** Bluetooth LE adapters (Veepeak OBDCheck BLE, Vgate iCar Pro BLE, ...): a notify + a write characteristic. */
@SuppressLint("MissingPermission")
class BleLink private constructor() : ObdLink {
    private var gatt: BluetoothGatt? = null
    private var tx: BluetoothGattCharacteristic? = null
    private val rx = LinkedBlockingQueue<String>()
    private val ready = LinkedBlockingQueue<Boolean>()

    private val cb = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(g: BluetoothGatt, status: Int, state: Int) {
            if (state == BluetoothProfile.STATE_CONNECTED) g.discoverServices()
            else ready.offer(false)
        }

        override fun onServicesDiscovered(g: BluetoothGatt, status: Int) {
            // prefer the usual UART-style services; otherwise any service with both notify and write
            val prefer = listOf("fff0", "ffe0", "18f0", "e7810a71")
            val svcs = g.services.sortedBy { s -> prefer.indexOfFirst { s.uuid.toString().startsWith("0000$it") || s.uuid.toString().startsWith(it) }.let { if (it < 0) 99 else it } }
            for (s in svcs) {
                val n = s.characteristics.firstOrNull { it.properties and (BluetoothGattCharacteristic.PROPERTY_NOTIFY or BluetoothGattCharacteristic.PROPERTY_INDICATE) != 0 }
                val w = s.characteristics.firstOrNull { it.properties and (BluetoothGattCharacteristic.PROPERTY_WRITE or BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE) != 0 }
                if (n != null && w != null) {
                    tx = w
                    g.setCharacteristicNotification(n, true)
                    n.getDescriptor(CCCD)?.let { d ->
                        val v = if (n.properties and BluetoothGattCharacteristic.PROPERTY_NOTIFY != 0)
                            BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE else BluetoothGattDescriptor.ENABLE_INDICATION_VALUE
                        if (Build.VERSION.SDK_INT >= 33) g.writeDescriptor(d, v) else { @Suppress("DEPRECATION") run { d.value = v; g.writeDescriptor(d) } }
                    } ?: ready.offer(true)
                    return
                }
            }
            ready.offer(false)
        }

        override fun onDescriptorWrite(g: BluetoothGatt, d: BluetoothGattDescriptor, status: Int) { ready.offer(true) }

        @Deprecated("pre-33")
        override fun onCharacteristicChanged(g: BluetoothGatt, c: BluetoothGattCharacteristic) {
            @Suppress("DEPRECATION") rx.offer(String(c.value ?: return))
        }

        override fun onCharacteristicChanged(g: BluetoothGatt, c: BluetoothGattCharacteristic, value: ByteArray) {
            rx.offer(String(value))
        }
    }

    override fun send(cmd: String, timeoutMs: Long): String {
        val g = gatt ?: return ""
        val c = tx ?: return ""
        rx.clear()
        val bytes = (cmd + "\r").toByteArray()
        val type = if (c.properties and BluetoothGattCharacteristic.PROPERTY_WRITE != 0)
            BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT else BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE
        if (Build.VERSION.SDK_INT >= 33) g.writeCharacteristic(c, bytes, type)
        else @Suppress("DEPRECATION") run { c.writeType = type; c.value = bytes; g.writeCharacteristic(c) }
        val sb = StringBuilder()
        val end = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < end) {
            val part = rx.poll(50, TimeUnit.MILLISECONDS) ?: continue
            sb.append(part)
            if (part.contains('>')) return sb.toString().substringBefore('>')
        }
        return sb.toString()
    }

    override fun close() { try { gatt?.disconnect(); gatt?.close() } catch (_: Exception) {} }

    companion object {
        fun open(ctx: Context, ad: BluetoothAdapter, address: String): BleLink {
            val l = BleLink()
            val dev: BluetoothDevice = ad.getRemoteDevice(address)
            l.gatt = dev.connectGatt(ctx, false, l.cb, BluetoothDevice.TRANSPORT_LE)
            val ok = l.ready.poll(15, TimeUnit.SECONDS) ?: false
            if (!ok) { l.close(); throw IllegalStateException("BLE adapter not answering") }
            return l
        }
    }
}
