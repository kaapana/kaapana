<template lang="pug">
    file-pond(
      allow-multiple="true"
      credits="false"
      :label-idle='labelIdle'
      label-tap-to-undo="Remove from list"
      :accepted-file-types='acceptedFileExtensions || acceptedFileTypes'
      :allow-file-type-validation='!acceptedFileExtensions'
      :before-add-file='beforeAddFile'
    )
</template>

<script>
import vueFilePond, { setOptions } from 'vue-filepond';
import FilePondPluginFileValidateType from 'filepond-plugin-file-validate-type'; // /dist/filepond-plugin-file-validate-type.esm.js';
import 'filepond/dist/filepond.min.css';

const FilePond = vueFilePond(FilePondPluginFileValidateType);

export default {
  name: 'upload',
  props: {
    labelIdle: String,
    acceptedFileTypes: Array,
    // File endings like ".tar.gz", checked by name because browsers report no reliable MIME type for archives
    acceptedFileExtensions: Array,
    onProcessFileStart: Function,
    onProcessFile: Function,
    url: {
      type: String,
      default: "/kaapana-backend/client/file"
    } 
  },
  components: {
    FilePond
  },
  methods: {
    beforeAddFile(file) {
      let filepath = file.relativePath == '' ? file.filename : file.relativePath
      file.setMetadata("filepath", filepath)
      if (!this.acceptedFileExtensions) {
        return true
      }
      const name = file.filename.toLowerCase()
      if (this.acceptedFileExtensions.some((ending) => name.endsWith(ending))) {
        return true
      }
      this.$notify({
        title: `${file.filename} is not a supported file type`,
        text: `Supported: ${this.acceptedFileExtensions.join(', ')}`,
        type: "error",
      })
      return false
    },
  },
  mounted() {
    setOptions({
      chunkUploads: true,
      chunkForce: true,
      chunkSize: 1024 * 1024 * 1,
      beforeAddFile: (file) => {
        let filepath = ""
        if (file.relativePath == '') {
          filepath = file.filename
        } else {
          filepath = file.relativePath
        }
        file.setMetadata("filepath", filepath)
      },
      onprocessfilestart: (file) => {
        if (typeof this.onProcessFileStart == "function") {
          this.onProcessFileStart(file)
        }
      },
      onprocessfile: (error, file) => {
        if (typeof this.onProcessFile == "function") {
          this.onProcessFile(error, file)
        }
      },
      server: {
        url: this.url,
      },
    });
  },
}
</script>