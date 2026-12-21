import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Release signing comes from keystore.properties (not in git) or environment variables in CI.
val ks = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}
fun secret(name: String, env: String): String? = ks.getProperty(name) ?: System.getenv(env)

android {
    namespace = "com.fuelwise.app"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.fuelwise.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 3
        versionName = "0.2.0"
    }
    signingConfigs {
        create("release") {
            val path = secret("storeFile", "FUELWISE_KEYSTORE")
            if (path != null) {
                storeFile = file(path)
                storePassword = secret("storePassword", "FUELWISE_KEYSTORE_PASSWORD")
                keyAlias = secret("keyAlias", "FUELWISE_KEY_ALIAS") ?: "fuelwise"
                keyPassword = secret("keyPassword", "FUELWISE_KEY_PASSWORD") ?: storePassword
            }
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            if (secret("storeFile", "FUELWISE_KEYSTORE") != null) signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
