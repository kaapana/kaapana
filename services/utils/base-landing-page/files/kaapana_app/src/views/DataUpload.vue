<template>
  <div class="dropzone">
    <IdleTracker />
    <v-container grid-list-lg text-left fluid>
      <h1>Data upload</h1>
      <v-alert v-if="selectedProject && selectedProject.is_archived" type="warning" prominent class="mb-4" icon="mdi-archive">
        This project is archived and is read-only. Data upload is disabled.
        Unarchive the project to enable uploads again.
      </v-alert>
      <v-row dense>
        <v-col cols="12">
          <v-card>
            <v-card-title class="text-h5">
              Option 1 (preferred): Using the DICOM receiver port.
            </v-card-title>
            <v-card-text>
              If you have images locally you can use e.g. DCMTK. However, any tool that
              sends images to a DICOM receiver can be used. The DICOMs are assigned to the project whose
              external ID (RACOON study shortcode) matches DICOM tag (0012,0020) ClinicalTrialProtocolID.
              Series without a matching project go to the admin project.
              <br />
              <br />
              <code>
                dcmsend -v {{ hostname }} 11113 --scan-directories --scan-pattern '*.dcm' --recurse
                {{ "<" }}data-dir-of-DICOM-images{{ ">" }}
              </code>
            </v-card-text>
          </v-card>
        </v-col>
        <v-col cols="12">
          <v-card :disabled="selectedProject && selectedProject.is_archived">
            <v-card-title class="text-h5">
              Option 2: Upload the data via the browser(experimental).
            </v-card-title>
            <v-card-text>
              <v-icon class="my-2" large>mdi-numeric-1-circle</v-icon>&nbsp; Make sure
              your data is correctly formatted for the upload.
              <v-btn color="primary" dark icon @click.stop="infoDialog = true">
                <v-icon color="primary" dark> mdi-information </v-icon>
              </v-btn>
              <br />

              <v-dialog v-model="infoDialog" width="60vw">
                <v-card>
                  <v-card-title class="text-h5">
                    How should the uploaded data look like?
                  </v-card-title>
                  <v-card-text>
                    <h3>Upload of DICOM data</h3>
                    <p>
                      DICOM data should be uploaded in a single compressed zip-file
                      containing folder(s) with DICOM files.
                    </p>
                    <h3>Upload NIfTI data</h3>
                    <p>
                      Since the platform works with the DICOM standard, NIfTI data is
                      converted to DICOMs by triggering the workflow
                      `convert-nifitis-to-dicoms-and-import-to-pacs`. If you have only
                      NIfTI files without segmentations, the files with file endings
                      `.nii.gz` or `.nii` can be uploaded in a compressed zip-file.
                    </p>
                    <p>
                      For NIfTI data kaapana supports multiple ways to specify metadata
                      for volumes and segmentations. Depending on the use case the data
                      has to be formated in one of the directory structures described in
                      the
                      <a href="https://kaapana.readthedocs.io/en/stable/user_guide/workflows.html#import-uploaded-nifti-files"
                        target="_blank">Kaapana documentation</a>.
                    </p>
                  </v-card-text>

                  <v-card-actions>
                    <v-spacer></v-spacer>
                    <v-btn color="primary" dark @click="() => (infoDialog = false)">
                      Got it!
                    </v-btn>
                  </v-card-actions>
                </v-card>
              </v-dialog>

              <v-icon class="my-2" large>mdi-numeric-2-circle</v-icon>&nbsp; Upload
              DICOMS, NIfTIs or any data you want to use in a workflow as a zip file via
              the dropzone.
              <upload labelIdle="Dicoms, ITK images or any other data" :onProcessFile="fileComplete"></upload>
              <br />
              <v-icon large>mdi-numeric-3-circle</v-icon>&nbsp;
              <v-btn color="primary" @click="() => (workflowDialog = true)">
                Import the data
                <v-icon>mdi-play-outline</v-icon>
              </v-btn>
            </v-card-text>
          </v-card>
        </v-col>

        <v-dialog v-model="workflowDialog" width="500">
          <WorkflowExecution :key="componentKey" :onlyLocal="true" kind_of_dags="import" :isDialog="true"
            @successful="() => (workflowDialog = false)" @cancel="() => (workflowDialog = false)" />
        </v-dialog>
      </v-row>
    </v-container>
  </div>
</template>

<script lang="ts">
import Vue from "vue";
import { mapGetters } from "vuex";
import Upload from "@/components/Upload.vue";
import IdleTracker from "@/components/IdleTracker.vue";
import WorkflowExecution from "@/components/WorkflowExecution.vue";

export default Vue.extend({
  components: {
    Upload,
    WorkflowExecution,
    IdleTracker,
  },
  data: () => ({
    workflowDialog: false,
    infoDialog: false,
    supported: true,
    componentKey: 0,
    hostname: "",
  }),
  mounted() {
    const { userAgent } = navigator;
    if (userAgent.includes("Firefox/")) {
      this.supported = false;
    } else {
      this.supported = true;
    }
    this.hostname = window.location.hostname;
  },
  computed: {
    ...mapGetters(["currentUser", "isAuthenticated", "selectedProject"]),
  },
  methods: {
    fileComplete(error: any, file: any) {
      // From: https://blog.logrocket.com/force-vue-component-re-render/
      this.componentKey += 1;
    },
  },
});
</script>

<style lang="scss">
.upload {
  margin-top: 10px;
  padding-top: 100px;
  padding-bottom: 10px;
}
</style>
