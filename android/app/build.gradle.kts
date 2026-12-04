plugins { id("com.android.application") }

android {
    namespace = "app.hush.android"
    compileSdk = 36
    defaultConfig {
        applicationId = "app.hush.android"
        minSdk = 26
        targetSdk = 36
        versionCode = 5
        versionName = "0.3.2"
    }
    buildTypes { debug { isMinifyEnabled = false } }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    testOptions { unitTests.isReturnDefaultValues = true }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20250517")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
}
