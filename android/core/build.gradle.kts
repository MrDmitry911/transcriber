// Ядро без Android: тот же код проверяется на обычном компьютере на записях речи.
plugins { id("org.jetbrains.kotlin.jvm") }
kotlin { compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) } }
java { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
dependencies {
    compileOnly("com.microsoft.onnxruntime:onnxruntime:1.32.0")
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.32.0")
    testImplementation("junit:junit:4.13.2")
}
tasks.test {
    maxHeapSize = "2g"
    listOf("models", "wav", "expect").forEach { k -> System.getProperty(k)?.let { systemProperty(k, it) } }
    testLogging { showStandardStreams = true }
}
