#!/bin/bash
# Kaapana control helper: run `./kaapanactl.sh deploy|install|report [options]` to deploy the platform,
# prepare servers, or gather microk8s diagnostics without touching other scripts manually.
# if unusual home dir of user: sudo dpkg-reconfigure apparmor
set -euf -o pipefail

# The kubeconfig microk8s maintains for itself, the same file microk8s.kubectl reads.
MICROK8S_KUBECONFIG="${MICROK8S_KUBECONFIG:-/var/snap/microk8s/current/credentials/client.config}"

function main() {
    init_colors
    # --kubeconfig beats $KUBECONFIG, so Helm targets the local microk8s cluster unless KUBE_CONTEXT is set
    HELM_BINARY="${HELM_EXECUTABLE:-helm}"
    HELM_EXECUTABLE="$HELM_BINARY --kubeconfig=$MICROK8S_KUBECONFIG"
    KUBECTL_EXECUTABLE="${KUBECTL_EXECUTABLE:-microk8s.kubectl}"
    KUBE="$KUBECTL_EXECUTABLE"
    IS_MICROK8S=true
    local subcommand="help"

    if [[ $# -gt 0 ]]; then
        case "$1" in
            help|--help|-h)
                subcommand="help"
                shift
                ;;
            deploy|install|report|offline-gpu|set-keycloak-admin-password)
                subcommand="$1"
                shift
                ;;
            --*|-*)
                subcommand="deploy"
                ;;
            *)
                echo -e "${RED}Unknown command: $1${NC}"
                print_usage
                exit 1
                ;;
        esac
    fi

    case "$subcommand" in
        help)
            print_usage
            ;;
        deploy)
            deploy "$@"
            ;;
        install)
            server_installation "$@"
            ;;
        report)
            load_kaapana_config
            QUIET="${QUIET:-false}"
            HELM_EXECUTABLE="${HELM_EXECUTABLE:-helm}"
            apply_namespace_config
            [ -n "${PLATFORM_PREFIX:-}" ] || get_platform_prefix_from_release || true
            create_report
            ;;
        offline-gpu)
            install_gpu_operator "$(dirname "$0")"
            ;;
        set-keycloak-admin-password)
            set_keycloak_admin_password
            ;;
        *)
            print_usage
            exit 1
            ;;
    esac
}


function detect_target_image_platform() {
    # MicroK8s supported platforms are amd64 and arm64: https://canonical.com/microk8s/docs/addons-test
    case "$(uname -m)" in
        x86_64|amd64)
            echo "linux/amd64"
            ;;
        aarch64|arm64)
            echo "linux/arm64"
            ;;
        *)
            echo "Unsupported architecture for Microk8s image import: $(uname -m)" >&2
            exit 1
            ;;
    esac
}

function offline_image_platform() {
    local platform_file="$SCRIPT_DIR/offline-image-platform"
    if [ -f "$platform_file" ]; then
        tr -d '[:space:]' < "$platform_file"
    else
        detect_target_image_platform
    fi
}

function print_usage() {
    local script_name
    script_name="$(basename "$0")"
    cat <<EOF
Usage: $script_name <command> [options]

Commands:
  deploy               Deploy or manage the Kaapana platform.
  install              Run the server installation helper.
  report               Generate a microk8s state report without deploying.
  offline-gpu          Install the GPU Operator for offline environments.
  set-keycloak-admin-password
                       Change the Keycloak admin password on a running platform.

Run '$script_name <command> --help' for command-specific options.
EOF
}

function prompt_required_value() {
    local var_name="$1"
    local prompt="$2"
    local secret="${3:-false}"
    local quiet_flag="${4:-false}"
    local current=""

    if [[ -n ${!var_name-} ]]; then
        current="${!var_name}"
    fi

    if [[ -n "$current" ]]; then
        return
    fi

    if [[ "$quiet_flag" == true ]]; then
        echo -e "${RED}${prompt} is required when running in quiet mode.${NC}"
        exit 1
    fi

    local value=""
    if [[ "$secret" == true ]]; then
        read -s -p "$prompt" value
        echo
    else
        read -p "$prompt" value
    fi

    if [[ -z "$value" ]]; then
        echo -e "${RED}A value is required for ${prompt}.${NC}"
        exit 1
    fi

    printf -v "$var_name" '%s' "$value"
}

function parse_chart_reference() {
    local ref="$1"
    ref="${ref#oci://}"

    if [[ -z "$ref" || "$ref" != *:* ]]; then
        echo -e "${RED}Chart reference must be in the form <registry>/<path>/<chart>:<version>. Got '$1'.${NC}"
        exit 1
    fi

    local registry_and_chart="${ref%:*}"
    local version="${ref##*:}"

    if [[ -z "$version" ]]; then
        echo -e "${RED}Chart reference is missing the version part after ':'.${NC}"
        exit 1
    fi

    local chart_name="${registry_and_chart##*/}"
    if [[ -z "$chart_name" || "$registry_and_chart" == "$chart_name" ]]; then
        echo -e "${RED}Chart reference must include a chart name (last segment after '/').${NC}"
        exit 1
    fi

    local registry_url="${registry_and_chart%/$chart_name}"
    if [[ -z "$registry_url" ]]; then
        echo -e "${RED}Unable to determine registry URL from chart reference '$1'.${NC}"
        exit 1
    fi

    PLATFORM_NAME="$chart_name"
    PLATFORM_VERSION="$version"
    CONTAINER_REGISTRY_URL="$registry_url"
    CHART_REFERENCE="$ref"

    echo -e "${GREEN}Using chart ${PLATFORM_NAME}:${PLATFORM_VERSION} from ${CONTAINER_REGISTRY_URL}${NC}"
}

function get_platform_prefix() {
    PLATFORM_PREFIX="${PLATFORM_PREFIX:-}"

    if [[ -n "$PLATFORM_PREFIX" ]]; then
        validate_platform_prefix
        return
    fi

    if [ ! "$QUIET" = "true" ]; then
        echo -e ""
        echo -e "${YELLOW}Please enter the platform prefix.${NC}" > /dev/stderr
        echo -e "${YELLOW}Used as the prefix for project namespaces ({prefix}-project-<short_id>).${NC}" > /dev/stderr
        read -e -p "**** platform prefix: " -i "$PLATFORM_PREFIX" PLATFORM_PREFIX
    else
        echo -e "${GREEN}QUIET: true -> PLATFORM_PREFIX: $PLATFORM_PREFIX ${NC}" > /dev/stderr
    fi

    validate_platform_prefix
}

function validate_platform_prefix() {
    # Must produce a valid k8s namespace when composed as "<prefix>-project-<short_id>".
    local max_prefix_len=46
    if [[ -z "$PLATFORM_PREFIX" ]]; then
        echo -e "${RED}PLATFORM_PREFIX must not be empty.${NC}"
        exit 1
    fi
    if ! [[ "$PLATFORM_PREFIX" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then
        echo -e "${RED}PLATFORM_PREFIX '$PLATFORM_PREFIX' is not a valid DNS-1123 label (lowercase alphanumerics and hyphens, must start/end alphanumeric).${NC}"
        exit 1
    fi
    local prefix_len
    prefix_len=$(printf '%s' "$PLATFORM_PREFIX" | wc -c)
    if (( prefix_len > max_prefix_len )); then
        echo -e "${RED}PLATFORM_PREFIX '$PLATFORM_PREFIX' is ${prefix_len} chars; must be <= ${max_prefix_len} to keep project namespaces within the 63-char k8s limit.${NC}"
        exit 1
    fi
    echo -e "${GREEN}Using PLATFORM_PREFIX: $PLATFORM_PREFIX${NC}"
}

# Recover PLATFORM_PREFIX from the already-deployed platform (global.platform_prefix)
# instead of asking the operator, e.g. when undeploying without --platform-prefix.
# Tries HELM_RELEASE_NAME first, then the other releases in HELM_NAMESPACE,
# which covers a platform deployed under another release name. Returns 1
# without setting PLATFORM_PREFIX if no release has the value.
function get_platform_prefix_from_release() {
    local namespace="$HELM_NAMESPACE"
    local release
    local prefix
    for release in "$HELM_RELEASE_NAME" $($HELM_EXECUTABLE -n "$namespace" ls --short 2>/dev/null); do
        prefix=$($HELM_EXECUTABLE get values "$release" -n "$namespace" -o json 2>/dev/null \
            | jq -r '.global.platform_prefix // empty' 2>/dev/null || true)
        if [ -n "$prefix" ]; then
            PLATFORM_PREFIX="$prefix"
            echo -e "${GREEN}Read PLATFORM_PREFIX from release '$release' (namespace '$namespace'): $PLATFORM_PREFIX${NC}"
            return 0
        fi
    done
    return 1
}

# Keycloak production policy: >=8 chars, 1 upper, 1 lower, 1 digit, 1 special.
# Only used to keep the *generated* password policy-compliant; entered passwords
# are never validated.
function _keycloak_password_ok() {
    local pw="$1"
    if [ "${#pw}" -ge 8 ] \
        && [[ "$pw" == *[[:upper:]]* ]] \
        && [[ "$pw" == *[[:lower:]]* ]] \
        && [[ "$pw" == *[[:digit:]]* ]] \
        && [[ "$pw" == *[^[:alnum:]]* ]]; then
        return 0
    fi
    return 1
}

function _generate_keycloak_password() {
    # Mixed 20-char pool; regenerate until policy-compliant (first try in
    # practice). || true guards SIGPIPE under pipefail.
    local pw=""
    while true; do
        pw=$(tr -dc 'A-Za-z0-9!#$%^&*' </dev/urandom 2>/dev/null | head -c 20 || true)
        if [ -z "$pw" ]; then
            pw=$(openssl rand -base64 24 2>/dev/null | tr -dc 'A-Za-z0-9!#$%^&*' | head -c 20 || true)
        fi
        if _keycloak_password_ok "$pw"; then break; fi
    done
    printf '%s' "$pw"
}

# Change the Keycloak admin password on a running platform without a full
# redeploy by re-running the bootstrap job with a new password. This reuses the
# bootstrap logic (the single source of truth): it authenticates via the
# kaapana-admin client, so the current admin password is not needed.
function set_keycloak_admin_password() {
    KUBECTL_EXECUTABLE="${KUBECTL_EXECUTABLE:-microk8s.kubectl}"
    ADMIN_NAMESPACE="${ADMIN_NAMESPACE:-admin}"
    local job_name="keycloak-bootstrap"

    if ! command -v jq >/dev/null 2>&1; then
        echo -e "${RED}jq is required for this command but was not found.${NC}"
        exit 1
    fi
    if [ ! -t 0 ]; then
        echo -e "${RED}set-keycloak-admin-password needs an interactive terminal.${NC}"
        exit 1
    fi

    # 1. Fetch the existing bootstrap job; it carries the full, correct spec
    #    (image, client secret, host) that we re-run with a new password.
    local job_json
    job_json=$($KUBECTL_EXECUTABLE get job "$job_name" -n "$ADMIN_NAMESPACE" -o json 2>/dev/null || true)
    if [ -z "$job_json" ]; then
        echo -e "${RED}Bootstrap job '$job_name' not found in namespace '$ADMIN_NAMESPACE'. The platform does not appear to be deployed.${NC}"
        exit 1
    fi

    # 2. Resolve the new password (empty entry generates a random, temporary one).
    local temporary=false new_pw
    read -rsp "$(echo -e "${YELLOW}New Keycloak admin password (empty = generate random): ${NC}")" new_pw
    echo
    if [ -z "$new_pw" ]; then
        new_pw=$(_generate_keycloak_password)
        temporary=true
    fi

    # 3. Patch the password env values and strip the runtime/immutable fields so
    #    the job can be re-applied. The Helm annotations are kept, so the release
    #    stays consistent and the next deploy reconciles the job normally.
    local patched
    patched=$(printf '%s' "$job_json" | jq \
        --arg pw "$new_pw" --arg tmp "$temporary" '
        .spec.template.spec.containers[0].env |= map(
            if .name == "KEYCLOAK_PASSWORD" then .value = $pw
            elif .name == "KAAPANA_ADMIN_PASSWORD_TEMPORARY" then .value = $tmp
            else . end)
        | del(
            .status,
            .metadata.uid, .metadata.resourceVersion, .metadata.creationTimestamp,
            .metadata.generation, .metadata.managedFields,
            .spec.selector,
            .spec.template.metadata.labels["controller-uid"],
            .spec.template.metadata.labels["batch.kubernetes.io/controller-uid"],
            .spec.template.metadata.labels["job-name"],
            .spec.template.metadata.labels["batch.kubernetes.io/job-name"])')

    # 4. Recreate the job and wait for it to finish.
    echo -e "${GREEN}Re-running the bootstrap job to apply the new password ...${NC}"
    $KUBECTL_EXECUTABLE delete job "$job_name" -n "$ADMIN_NAMESPACE" --wait=true >/dev/null 2>&1 || true
    if ! printf '%s' "$patched" | $KUBECTL_EXECUTABLE apply -f - >/dev/null; then
        echo -e "${RED}Could not re-create the bootstrap job.${NC}"
        exit 1
    fi

    if ! $KUBECTL_EXECUTABLE wait --for=condition=complete "job/$job_name" \
        -n "$ADMIN_NAMESPACE" --timeout=120s >/dev/null 2>&1; then
        echo -e "${RED}The bootstrap job did not complete. Logs:${NC}"
        $KUBECTL_EXECUTABLE logs "job/$job_name" -n "$ADMIN_NAMESPACE" --tail=30 2>/dev/null || true
        exit 1
    fi

    echo -e ""
    echo -e "${YELLOW}══════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Keycloak admin password updated:${NC}"
    echo -e "${GREEN}    $new_pw${NC}"
    if [ "$temporary" = true ]; then
        echo -e "${YELLOW}  Temporary - change it on first login in the Keycloak UI.${NC}"
    fi
    echo -e "${YELLOW}══════════════════════════════════════════════════${NC}"
    echo -e ""
}

function deploy() {

    PLATFORM_NAME="${PLATFORM_NAME:-}"
    PLATFORM_VERSION="${PLATFORM_VERSION:-}"
    # Helm release name of the platform. Independent of the chart name, so
    # a renamed platform chart (e.g. a distribution) is the same release.
    HELM_RELEASE_NAME="${HELM_RELEASE_NAME:-kaapana-admin-chart}"
    CONTAINER_REGISTRY_URL="${CONTAINER_REGISTRY_URL:-}"
    CONTAINER_REGISTRY_USERNAME="${CONTAINER_REGISTRY_USERNAME:-}"
    CONTAINER_REGISTRY_PASSWORD="${CONTAINER_REGISTRY_PASSWORD:-}"
    CHART_REFERENCE="${CHART_REFERENCE:-}"
    PLAIN_HTTP="${PLAIN_HTTP:-false}"
    KUBE_HELM_INSTALL_TIMEOUT="${KUBE_HELM_INSTALL_TIMEOUT:-}"
    KUBE_HELM_DELETION_TIMEOUT="${KUBE_HELM_DELETION_TIMEOUT:-}"

    script_name=`basename "$0"`

    if [ -z ${http_proxy+x} ] || [ -z ${https_proxy+x} ]; then
        http_proxy=""
        https_proxy=""
    fi
    export HELM_EXPERIMENTAL_OCI=1
    load_kaapana_config
    ### Parsing command line arguments:
    usage="$(basename "$0")

    _Flag: --undeploy undeploys the current platform
    _Flag: --no-hooks will purge all kubernetes deployments and jobs as well as all helm charts. Use this if the undeployment fails or runs forever.
    _Flag: --auto-no-hooks enables an automatic --no-hooks fallback during undeployment. When enabled, charts still 'uninstalling' after the normal uninstall pass are retried with --no-hooks.
    _Flag: --install-certs set new HTTPS-certificates for the platform
    _Flag: --remove-all-images-ctr will delete all images from Microk8s (containerd)
    _Flag: --remove-all-images-docker will delete all Docker images from the system
    _Flag: --nuke-pods will force-delete all pods of the Kaapana deployment namespaces.
    _Flag: --set-keycloak-admin-password prompt for the Keycloak admin password (an empty entry generates a random one); without this flag a random password is generated. The password is always printed after the deploy
    _Flag: --quiet, meaning non-interactive operation
    _Flag: --offline, using prebuilt tarball and chart (--chart-path required!)
    _Flag: --no-migration, disable automatic migration between versions
    _Flag: --check-system, check health of all resources in the platform release and kaapana-platform-chart
    _Flag: --report, create a report of the state of the microk8s cluster
    _Flag: --plain-http, use insecure HTTP when talking to the registry (default HTTPS, use --no-plain-http to force it)

    _Argument: --chart [registry/path/chart:version]
    _Argument: --platform-name [Helm chart name]
    _Argument: --release-name [Helm release name of the platform, default: kaapana-admin-chart]
    _Argument: --platform-version [Helm chart version]
    _Argument: --platform-prefix [Prefix for project namespaces, required]
    _Argument: --registry-url [OCI registry URL]
    _Argument: --username [Docker registry username]
    _Argument: --password [Docker registry password]
    _Argument: --port [Set main https-port]
    _Argument: --chart-path [path-to-chart-tgz]
    _Argument: --kube-helm-install-timeout [seconds]
    _Argument: --kube-helm-deletion-timeout [seconds]
    _Argument: --import-images-tar [path-to-a-tarball]"

    QUIET=false
    DO_UNDEPLOY=false
    DO_CHECK_SYSTEM=false

    POSITIONAL=()
    while [[ $# -gt 0 ]]
    do
        key="$1"

        case $key in

            -h|--help)
                echo -e "${YELLOW}$usage${NC}"
                exit 0
            ;;

            -u|--username)
                CONTAINER_REGISTRY_USERNAME="$2"
                echo -e "${GREEN}SET CONTAINER_REGISTRY_USERNAME! $CONTAINER_REGISTRY_USERNAME ${NC}";
                shift # past argument
                shift # past value
            ;;

            --platform-name)
                PLATFORM_NAME="$2"
                echo -e "${GREEN}SET PLATFORM_NAME: $PLATFORM_NAME ${NC}"
                shift
                shift
            ;;

            --release-name)
                HELM_RELEASE_NAME="$2"
                echo -e "${GREEN}SET HELM_RELEASE_NAME: $HELM_RELEASE_NAME ${NC}"
                shift
                shift
            ;;

            --platform-version)
                PLATFORM_VERSION="$2"
                echo -e "${GREEN}SET PLATFORM_VERSION: $PLATFORM_VERSION ${NC}"
                shift
                shift
            ;;

            --platform-prefix)
                PLATFORM_PREFIX="$2"
                echo -e "${GREEN}SET PLATFORM_PREFIX: $PLATFORM_PREFIX ${NC}"
                shift
                shift
            ;;

            --registry-url)
                CONTAINER_REGISTRY_URL="$2"
                echo -e "${GREEN}SET CONTAINER_REGISTRY_URL: $CONTAINER_REGISTRY_URL ${NC}"
                shift
                shift
            ;;

            --chart)
                CHART_REFERENCE="$2"
                parse_chart_reference "$CHART_REFERENCE"
                shift
                shift
            ;;

            -p|--password)
                CONTAINER_REGISTRY_PASSWORD="$2"
                echo -e "${GREEN}SET CONTAINER_REGISTRY_PASSWORD!${NC}";
                shift # past argument
                shift # past value
            ;;

            -d|--domain)
                DOMAIN="$2"
                echo -e "${GREEN}SET DOMAIN!${NC}";
                shift # past argument
                shift # past value
            ;;

            --port)
                HTTPS_PORT="$2"
                echo -e "${GREEN}SET PORT!${NC}";
                shift # past argument
                shift # past value
            ;;

            --kube-helm-install-timeout)
                KUBE_HELM_INSTALL_TIMEOUT="$2"
                echo -e "${GREEN}SET KUBE_HELM_INSTALL_TIMEOUT: $KUBE_HELM_INSTALL_TIMEOUT ${NC}"
                shift
                shift
            ;;

            --kube-helm-deletion-timeout)
                KUBE_HELM_DELETION_TIMEOUT="$2"
                echo -e "${GREEN}SET KUBE_HELM_DELETION_TIMEOUT: $KUBE_HELM_DELETION_TIMEOUT ${NC}"
                shift
                shift
            ;;

            --chart-path)
                CHART_PATH="$2"
                echo -e "${GREEN}SET CHART_PATH: $CHART_PATH !${NC}";
                shift # past argument
                shift # past value
            ;;

            --import-images-tar)
                TAR_PATH="$2"
                echo -e "${GREEN}SET TAR_PATH: $TAR_PATH !${NC}";
                import_container_images_tar
                exit 0
            ;;

            --set-keycloak-admin-password)
                SET_KEYCLOAK_ADMIN_PASSWORD=true
                shift # past argument
            ;;

            --quiet)
                QUIET=true
                shift # past argument
            ;;

            --offline)
                OFFLINE_MODE=true
                echo -e "${GREEN}Deploying in offline mode!${NC}"
                shift # past argument
            ;;

            --plain-http)
                PLAIN_HTTP=true
                echo -e "${YELLOW}Using insecure plain HTTP for registry access.${NC}"
                shift
            ;;

            --no-migration)
                MIGRATION_ENABLED=false
                echo -e "${YELLOW}Migration disabled via CLI (--no-migration).${NC}"
                shift # past argument
            ;;

            --install-certs)
                if [ "$PREFIX_ALL_NAMESPACES" = "true" ] && [ -z "${PLATFORM_PREFIX:-}" ]; then
                    get_platform_prefix_from_release || true
                fi
                apply_namespace_config
                install_certs
                exit 0
            ;;

            --remove-all-images-ctr)
                delete_all_images_microk8s
                exit 0
            ;;

            --remove-all-images-docker)
                delete_all_images_docker
                exit 0
            ;;

            --no-hooks)
                echo -e "${YELLOW}Starting undeployment ...${NC}"
                NO_HOOKS="--no-hooks"
                echo -e "${YELLOW}Using --no-hooks${NC}"
                delete_deployment
                clean_up_kubernetes
                exit 0
            ;;

            --auto-no-hooks)
                AUTO_NO_HOOKS=true
                echo -e "${YELLOW}Automatic --no-hooks fallback enabled${NC}"
                shift
            ;;

            --nuke-pods)
                while true; do
                    read -e -p "Do you really want to nuke all pods? -> Not recommended!" -i " no" yn
                    case $yn in
                        [Yy]* )
                        nuke_pods
                        delete_deployment
                        clean_up_kubernetes
                        break;;
                        [Nn]* ) echo "${YELLOW}Pods will be kept${NC}"; break;;
                        * ) echo "Please answer yes or no.";;
                    esac
                done
                exit 0
            ;;

            --undeploy)
                DO_UNDEPLOY=true
                shift
            ;;

            --re-deploy)
                delete_deployment
                deploy_chart
                exit 0
            ;;

            --report)
                apply_namespace_config
                [ -n "${PLATFORM_PREFIX:-}" ] || get_platform_prefix_from_release || true
                create_report
                exit 0
            ;;

            --check-system)
                DO_CHECK_SYSTEM=true
                shift
            ;;

            *)    # unknown option
                echo -e "${RED}unknown parameter: $key ${NC}"
                echo -e "${YELLOW}$usage${NC}"
                exit 1
            ;;


        esac
    done

    # NO_HOOKS and AUTO_NO_HOOKS should be distinct, NO_HOOKS always takes precedence over AUTO_NO_HOOKS
    if [ "${NO_HOOKS:-}" = "true" ]; then
        AUTO_NO_HOOKS=false
    fi

    apply_namespace_config

    if [ "$DO_UNDEPLOY" = "true" ]; then
        delete_deployment
        exit 0
    fi

    if [ "$DO_CHECK_SYSTEM" = "true" ]; then
        require_microk8s_kubeconfig || exit 1
        validate_platform_prefix
        check_system "$HELM_RELEASE_NAME" "$HELM_NAMESPACE"
        check_system kaapana-platform-chart "$HELM_NAMESPACE"
        check_system "${PLATFORM_PREFIX}-project-admin" "$ADMIN_NAMESPACE"
        exit 0
    fi

    setup_storage_provider

    if [[ -n "$CHART_PATH" ]]; then
        PLATFORM_VERSION=$( $HELM_EXECUTABLE show chart ${CHART_PATH} | grep '^version:' | awk '{print $2}' )
        PLATFORM_NAME=$( $HELM_EXECUTABLE show chart ${CHART_PATH} | grep '^name:' | awk '{print $2}' )
    fi

    if [ "${OFFLINE_MODE,,}" == true ]; then
        CONTAINER_REGISTRY_USERNAME=""
        CONTAINER_REGISTRY_PASSWORD=""
        prompt_required_value CONTAINER_REGISTRY_URL "Enter the container registry url: " false "$QUIET"
    fi

    if [[ -z "$PLATFORM_NAME" || -z "$PLATFORM_VERSION" || -z "$CONTAINER_REGISTRY_URL" ]]; then
        prompt_required_value CHART_REFERENCE "Enter the kaapana chart (registry/path/chart:version): " false "$QUIET"
        parse_chart_reference "$CHART_REFERENCE"
    fi

    get_platform_prefix

    if [ "${OFFLINE_MODE,,}" != true ]; then
        prompt_required_value CONTAINER_REGISTRY_USERNAME "Enter the container registry username: " false "$QUIET"
        prompt_required_value CONTAINER_REGISTRY_PASSWORD "Enter the container registry password: " true "$QUIET"
    fi

    if [ ! -z $INSTANCE_UID ]; then
        echo ""
        echo "Setting INSTANCE_UID: $INSTANCE_UID namespaces ..."
        SERVICES_NAMESPACE="$INSTANCE_UID-$SERVICES_NAMESPACE"
        # ADMIN_NAMESPACE="$INSTANCE_UID-$ADMIN_NAMESPACE"
        EXTENSIONS_NAMESPACE="$INSTANCE_UID-$EXTENSIONS_NAMESPACE"
        HELM_NAMESPACE="$INSTANCE_UID-$HELM_NAMESPACE"

        FAST_DATA_DIR="$FAST_DATA_DIR-$INSTANCE_UID"
        SLOW_DATA_DIR="$SLOW_DATA_DIR-$INSTANCE_UID"

        INCLUDE_REVERSE_PROXY=true
    fi
    echo ""
    echo "HELM_NAMESPACE:       $HELM_NAMESPACE "
    echo "ADMIN_NAMESPACE:      $ADMIN_NAMESPACE "
    echo "SERVICES_NAMESPACE:   $SERVICES_NAMESPACE "
    echo "EXTENSIONS_NAMESPACE: $EXTENSIONS_NAMESPACE "
    echo ""
    echo "FAST_DATA_DIR: $FAST_DATA_DIR "
    echo "SLOW_DATA_DIR: $SLOW_DATA_DIR "
    echo ""

    # nvidia-smi shows the GPUs of this machine, which are the cluster's only on microk8s; otherwise GPU_SUPPORT is a setting
    if [ "$IS_MICROK8S" != true ]; then
        echo "${YELLOW}Not a local microk8s cluster: GPU_SUPPORT=$GPU_SUPPORT (setting in load_kaapana_config)${NC}"
    elif command -v nvidia-smi &> /dev/null && nvidia-smi
    then
        echo "${GREEN}Nvidia GPU detected!${NC}"
        GPU_SUPPORT=true
    else
        echo "${YELLOW}No GPU detected...${NC}"
        GPU_SUPPORT=false
    fi

    if [ "$IS_MICROK8S" = true ]; then
        preflight_checks
    fi
    require_microk8s_kubeconfig || exit 1

    echo -e "${YELLOW}Get helm deployments...${NC}"
    deployments=$(
    # Helm 3 vs Helm 4:
    # - Helm 3 needs `helm list -a` to show all releases (no --no-headers flag).
    # - Helm 4 removed `-a` and `helm list` already lists all statuses by default.
    #   See: https://helm.sh/docs/v3/helm/helm_list/ and https://helm.sh/docs/helm/helm_list/
    #
    # Try Helm 3 syntax first; if it fails (e.g. unknown flag -a), fall back to Helm 4 syntax.
    $HELM_EXECUTABLE -n "$HELM_NAMESPACE" ls --short -a 2>/dev/null || \
    $HELM_EXECUTABLE -n "$HELM_NAMESPACE" ls --short --no-headers 2>/dev/null
    )
    echo "Current deployments: "
    echo $deployments

    if grep -qxF "$HELM_RELEASE_NAME" <<< "$deployments" && [[ ! $QUIET = true ]];then
        echo -e "${YELLOW}$HELM_RELEASE_NAME already deployed!${NC}"
        PS3='select option: '
        options=("Un- and Re-deploy" "Undeploy" "Quit")
        select opt in "${options[@]}"
        do
            case $opt in
                "Un- and Re-deploy")
                    echo -e "${YELLOW}Starting Un- and Re-deployment ...${NC}"
                    delete_deployment
                    deploy_chart
                    break
                    ;;
                "Undeploy")
                    echo -e "${YELLOW}Starting undeployment ...${NC}"
                    delete_deployment
                    exit 0
                    ;;
                "Quit")
                    echo -e "${YELLOW}abort.${NC}"
                    exit 0
                    ;;
                *) echo "invalid option $REPLY";;
            esac
        done
    elif grep -qxF "$HELM_RELEASE_NAME" <<< "$deployments" && [[ $QUIET = true ]];then
        echo -e "${RED}Project already deployed!${NC}"
        echo -e "${RED}abort.${NC}"
        exit 1

    else
        echo -e "${GREEN}No previous deployment found -> deploy ${NC}"
        deploy_chart
    fi
}

function server_installation() {
    init_colors
    SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
    OS_PRESENT=$(awk -F= '/^NAME/{print $2}' /etc/os-release)
    OS_PRESENT="${OS_PRESENT%\"}"
    OS_PRESENT="${OS_PRESENT#\"}"
    REAL_USER=${SUDO_USER:-$USER}
    if [ -v SUDO_USER ]; then
        USER_HOME=$(getent passwd $SUDO_USER | cut -d: -f6)
    else
        USER_HOME=$HOME
    fi

    if [ "$EUID" -ne 0 ]
    then echo -e "Please run the script with root privileges!";
        exit 1
    fi
    echo ""
    echo -e "${GREEN}OS:        $OS_PRESENT ${NC}";
    echo -e "${GREEN}REAL_USER: $REAL_USER ${NC}";
    echo -e "${GREEN}USER_HOME: $USER_HOME ${NC}";
    echo ""

    DEFAULT_MICROK8S_VERSION=1.36/stable
    DEFAULT_HELM_VERSION=latest/stable

    ### Parsing command line arguments:
    usage="$(basename "$0")

    _Flag: -q   --quiet      will activate quiet mode (default: false)
    _Flag:      --uninstall  removes microk8s and helm from the system
    _Flag:      --offline    offline installation for snap packages (expects '*.snap' and '*.assert' files within the working dir)

    _Argument: -mv --microk8s-version [opt]
    where opt is:
        default: $DEFAULT_MICROK8S_VERSION

    _Argument: -os --operating-system [opt]
    where opt is:
        AlmaLinux --> AlmaLinux
        Ubuntu    --> Ubuntu
        default: $OS_PRESENT"

    QUIET=NA
    OFFLINE_SNAPS=NA
    SET_MICROK8S_VERSION=false
    DNS=""

    POSITIONAL=()
    while [[ $# -gt 0 ]]
    do
        key="$1"

        case $key in

            -h|--help)
                echo -e "${YELLOW}$usage ${NC}";
                exit 0
            ;;

            -os|--operating-system)
                OS_PRESENT="$2"
                echo -e "${GREEN}OS set to: $OS_PRESENT ${NC}";
                shift # past argument
                shift # past value
            ;;

            -mv|--microk8s-version)
                DEFAULT_MICROK8S_VERSION="$2"
                SET_MICROK8S_VERSION=true
                echo -e "${GREEN}Kubernetes version set to: $DEFAULT_MICROK8S_VERSION ${NC}";
                shift # past argument
                shift # past value
            ;;

            -q|--quiet)
                echo -e "${GREEN}QUIET-MODE activated!${NC}";
                QUIET=true
                shift # past argument
            ;;

            --offline)
                OFFLINE_SNAPS=true
                echo -e "${GREEN}SET OFFLINE_SNAPS: $OFFLINE_SNAPS !${NC}";
                shift # past argument
            ;;

            --install-ubuntu-packages)
                install_packages_ubuntu
                exit 0
            ;;

            --install-almalinux-packages)
                install_packages_almalinux
                exit 0
            ;;

            --uninstall)
                uninstall
                exit 0
            ;;

            *)    # unknown option
                echo -e "${RED}UNKNOWN ARGUMENT: $key!${NC}";
                echo -e "$usage";
                exit 1
            ;;
        esac
    done


    # In offline mode the bundled *.snap file decides the Kubernetes version, so -mv cannot
    # influence what is installed. It would only mis-pin the snap channel, making a later
    # refresh cross Kubernetes minor versions.
    if [ "$OFFLINE_SNAPS" = "true" ] && [ "$SET_MICROK8S_VERSION" = "true" ]; then
        echo -e "${RED}ERROR: -mv/--microk8s-version cannot be combined with --offline.${NC}"
        echo -e "${RED}       The offline installer ships a fixed microk8s version; rerun without -mv.${NC}"
        exit 1
    fi

    case "$OS_PRESENT" in
        "AlmaLinux")
            echo -e "${GREEN}Starting AlmaLinux installation...${NC}";
            install_proxy_environment
            install_packages_almalinux
            install_core core20 # for microk8s
            install_core core24 # for helm
            install_snapd # for helm
            install_helm
            install_microk8s
        ;;

        "Ubuntu")
            echo -e "${GREEN}Starting Ubuntu installation...${NC}";
            install_proxy_environment
            install_packages_ubuntu
            install_core core20 # for microk8s
            install_core core24 # for helm
            install_snapd # for helm
            install_helm
            install_microk8s
        ;;

        *)
            echo "${RED}Your OS: $OS_PRESENT is not supported at the moment.${NC}"
            echo "${RED}This scripts suppors: Ubuntu and AlmaLinux${NC}"
            echo -e "$usage"
            exit 1
    esac
}

function install_proxy_environment {
    echo "${YELLOW}Checking proxy settings ...${NC}"
    if [ ! "$QUIET" = "true" ];then
        if [ ! -v http_proxy ]; then
            echo "${RED}No proxy has been found!${NC}"
            while true; do
                read -p "Is this correct and you don't need a proxy?" yn
                    case $yn in
                        [Yy]* ) export http_proxy="" https_proxy=""; break;;
                        [Nn]* ) echo "please configure your system proxy (http_proxy + https_proxy -> /etc/environment)" && exit;;
                        * ) echo "Please answer yes or no.";;
                    esac
            done
        else
            echo "${GREEN}Proxy ok!${NC}"
            install_no_proxy_environment
        fi
    else
        echo "QUIET = true";
        if [ ! -v http_proxy ]; then
            export http_proxy="" https_proxy=""
        fi
    fi
}


function install_no_proxy_environment {
    # Note: This script makes sure no_proxy configuration is configured correctly so microk8s doesn't send cluster traffic to the
    #       proxy server. The specific settings for ip ranges used by microk8s to request external resource might change in the future
    #       and are (currently) described here: https://microk8s.io/docs/install-proxy
    echo "${GREEN}Checking no_proxy settings${NC}"
    if [ ! -v no_proxy ] && [ ! -v NO_PROXY ]; then
        echo "${YELLOW}no_proxy not found, setting it and adding ${HOSTNAME}${NC}"
        echo "NO_PROXY=127.0.0.1,$HOSTNAME,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" >> /etc/environment
        echo "no_proxy=127.0.0.1,$HOSTNAME,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" >> /etc/environment
    else
        echo "${YELLOW}no_proxy | NO_PROXY found - check if complete ...!${NC}"

        if [ -v no_proxy ]; then
                no_proxy=$no_proxy
        else
                no_proxy=$NO_PROXY
        fi

        # remove any " from no_proxy ENV
        no_proxy=$( echo $no_proxy | sed 's/"//g')

        if [[ $no_proxy == *"172.16.0.0/16"* ]]; then
            echo "${GREEN}NO_PROXY is already configured correctly ...${NC}"
            return
        fi

        if grep -Fq "NO_PROXY" /etc/environment
        then
            sed -i "/NO_PROXY/c\NO_PROXY=$no_proxy,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" /etc/environment
        else
            echo "NO_PROXY=127.0.0.1,$HOSTNAME,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" >> /etc/environment
        fi

        if grep -Fq "no_proxy" /etc/environment
        then
            sed -i "/no_proxy/c\no_proxy=$no_proxy,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" /etc/environment
        else
            echo "no_proxy=127.0.0.1,$HOSTNAME,10.0.0.0/8,192.168.0.0/16,172.16.0.0/16" >> /etc/environment
        fi
    fi
    echo "${GREEN}Source /etc/environment ${NC}"
    source /etc/environment
}

function install_packages_almalinux {
    echo "${YELLOW}Check packages...${NC}"
    if ! sudo dnf install -y kernel-modules-extra-$(uname -r); then
        echo -e "${RED}kernel-modules-extra is not available for the running kernel $(uname -r).${NC}"
        echo -e "${YELLOW}Update the kernel with 'sudo dnf upgrade -y kernel kernel-modules-extra', reboot and restart this script.${NC}"
        exit 1
    fi
    if [ -x "$(command -v snap)" ] && [ -x "$(command -v jq)" ]; then
        echo "${GREEN}Snap installed.${NC}"
    else

        echo "${YELLOW}Enable epel-release${NC}"
        yum install -y epel-release
        echo "${YELLOW}YUM update & upgrade${NC}"
        set +e
        yum check-update -y
        yum clean all -y
        yum update -y
	    yum upgrade -y
        set -e

        echo "${YELLOW}Installing snap, nano, jq, curl and bind-utils${NC}"
        yum install -y snapd nano jq curl bind-utils
    fi

    echo "${YELLOW}Enabling snap${NC}"
    systemctl enable --now snapd.socket
    systemctl start snapd

    if [ ! -e /snap ]; then
        echo "${YELLOW}Creating /snap symlink required for classic confinement${NC}"
        ln -s /var/lib/snapd/snap /snap
    fi

    if [[ ":$PATH:" != *":/snap/bin:"* ]]; then
        echo "${YELLOW}Adding /snap/bin to PATH${NC}"
        export PATH="$PATH:/snap/bin"
    fi
    if [ ! -f /etc/profile.d/microk8s-snap-path.sh ]; then
        echo 'export PATH="$PATH:/snap/bin"' | tee /etc/profile.d/microk8s-snap-path.sh > /dev/null
        chmod 644 /etc/profile.d/microk8s-snap-path.sh
    fi

    echo "${YELLOW}Waiting for snap ...${NC}"
    snap wait system seed.loaded

    # If proxy is set, configure snapd systemd environment
    if [ -n "$http_proxy" ]; then
        echo "${YELLOW}Configuring snapd to use proxy ...${NC}"
        mkdir -p /etc/systemd/system/snapd.service.d/
        tee /etc/systemd/system/snapd.service.d/override.conf > /dev/null <<EOF
[Service]
Environment="http_proxy=$http_proxy"
Environment="https_proxy=$http_proxy"
EOF

        systemctl daemon-reload
        systemctl restart snapd

        snap set system proxy.http="$http_proxy"
        snap set system proxy.https="$http_proxy"
    else
        echo "${GREEN}No snap proxy needed${NC}"
    fi
}

function install_packages_ubuntu {
    if [ -x "$(command -v nano)" ] && [ -x "$(command -v jq)" ] && [ -x "$(command -v snap)" ]; then
        echo "${GREEN}snap,nano and jq already installed.${NC}"
    else
        echo "${YELLOW}Check if apt is locked ...${NC}"
        i=0
        tput sc

        while [ fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 ] || [ fuser /var/lib/dpkg/lock >/dev/null 2>&1 ]; do
            case $(($i % 4)) in
                0 ) j="-" ;;
                1 ) j="\\" ;;
                2 ) j="|" ;;
                3 ) j="/" ;;
            esac
            tput rc
            echo -en "\r[$j] Waiting for other software managers to finish ..."
            sleep 0.5
            ((i=i+1))
        done

        echo "${YELLOW}APT update & upgrade${NC}"
        apt update
        if [ ! "$QUIET" = "true" ]; then
            apt upgrade -y
        else
            # does not work
            export DEBIAN_FRONTEND=noninteractive
            apt upgrade -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"
        fi

        echo "${YELLOW}Installing nano,jq,curl,net-tools ...${NC}"
        apt install -y nano jq curl net-tools

        if [ -x "$(command -v snap)" ]; then
            echo "${GREEN}Snap ok.${NC}"
        else
            echo "${YELLOW}Snap not installed! ${NC}"
            apt install -y snapd
            echo "${YELLOW}Snap has been installed -> reboot needed! ${NC}"
            echo "${YELLOW}Please restart this script afterwards. ${NC}"
            echo "${YELLOW}Please reboot now ${NC}"
            exit 0
        fi
    fi
}


function insert_text {
    search_string=$(echo "$1" | sed "s/--//")
    search_string=$(echo "$search_string" | sed "s/help/--help/")
    insert_string=$1
    filepath=$2
    rc=1

    echo "${YELLOW}Checking $insert_string in $filepath.. ${NC}"
    [ -f $filepath ] || { echo "$filepath does not exist! -> abort." && exit 1; }
    grep -q "$search_string" $filepath && echo "${YELLOW}SKIPPED: $insert_string ....${NC}" || { echo "${GREEN}Setting: $insert_string >> $filepath ${NC}" && rc=0 && sh -c "echo '$insert_string' >> $filepath"; }
    return $rc
}


function install_core {
    local package_name=$1
    echo "${YELLOW}Checking if ${package_name} is installed ... ${NC}"
    if ls -l /var/lib/snapd/snaps | grep ${package_name} ;
    then
        echo ""
        echo "${GREEN}${package_name} is already installed ...${NC}"
        echo "${GREEN}-> skipping installation ${NC}"
        echo ""
    else
        echo "${YELLOW}${package_name} is not installed -> start installation ${NC}"
        if [ "$OFFLINE_SNAPS" = "true" ]; then
            echo "${YELLOW} -> ${package_name} offline installation! ${NC}"
            snap_path=$SCRIPT_DIR/${package_name}.snap
            assert_path=$SCRIPT_DIR/${package_name}.assert
            [ -f $snap_path ] && echo "${GREEN}$snap_path exists ... ${NC}" || (echo "${RED}$snap_path does not exist -> exit ${NC}" && exit 1)
            [ -f $assert_path ] && echo "${GREEN}$assert_path exists ... ${NC}" || (echo "${RED}$assert_path does not exist -> exit ${NC}" && exit 1)
            snap ack $assert_path
            snap install --classic $snap_path
        else
            echo "${YELLOW}${package_name} will be automatically installed ...${NC}"
        fi
    fi
}


function install_helm {
    if command -v helm &> /dev/null
    then
        echo ""
        echo "${GREEN}Helm is already installed ...${NC}"
        echo "${GREEN}-> skipping installation ${NC}"
        echo ""
    else
        echo "${YELLOW}Helm is not installed -> start installation ${NC}"
        if [ "$OFFLINE_SNAPS" = "true" ];then
            echo "${YELLOW} -> Helm offline installation! ${NC}"
            snap_path=$SCRIPT_DIR/helm.snap
            assert_path=$SCRIPT_DIR/helm.assert
            [ -f $snap_path ] && echo "${GREEN}$snap_path exists ... ${NC}" || (echo "${RED}$snap_path does not exist -> exit ${NC}" && exit 1)
            [ -f $assert_path ] && echo "${GREEN}$assert_path exists ... ${NC}" || (echo "${RED}$assert_path does not exist -> exit ${NC}" && exit 1)
            snap ack $assert_path
            snap install --classic $snap_path
        else
            echo "${YELLOW}Installing Helm v$DEFAULT_HELM_VERSION ...${NC}"
            snap install helm --classic --channel=$DEFAULT_HELM_VERSION
        fi
    fi
}

function install_snapd {
    local package_name="snapd"
    echo "${YELLOW}Checking if ${package_name} is installed ... ${NC}"
    if ls -l /var/lib/snapd/snaps | grep "${package_name}\.snap" ;
    then
        echo ""
        echo "${GREEN}${package_name} is already installed ...${NC}"
        echo "${GREEN}-> skipping installation ${NC}"
        echo ""
    else
        echo "${YELLOW}${package_name} is not installed -> start installation ${NC}"
        if [ "$OFFLINE_SNAPS" = "true" ]; then
            echo "${YELLOW} -> ${package_name} offline installation! ${NC}"
            snap_path=$SCRIPT_DIR/${package_name}.snap
            assert_path=$SCRIPT_DIR/${package_name}.assert
            [ -f $snap_path ] && echo "${GREEN}$snap_path exists ... ${NC}" || (echo "${RED}$snap_path does not exist -> exit ${NC}" && exit 1)
            [ -f $assert_path ] && echo "${GREEN}$assert_path exists ... ${NC}" || (echo "${RED}$assert_path does not exist -> exit ${NC}" && exit 1)
            snap ack $assert_path
            snap install --classic $snap_path
        else
            echo "${YELLOW}${package_name} will be automatically installed ...${NC}"
        fi
    fi
}


function dns_check {
    if [ ! -z "$DNS" ]; then
        echo "${GREEN}${NC}"
        echo "${GREEN}DNS has been manually configured to '$DNS' ...${NC}"
        echo "${GREEN}${NC}"
    else
        if [ "$OFFLINE_SNAPS" != "true" ];then
            echo "${GREEN}Checking server DNS settings ...${NC}"

            if command -v nslookup &> /dev/null; then
                TOOL="nslookup"
            elif command -v dig &> /dev/null; then
                TOOL="dig"
            else
                echo -e "${RED}Neither nslookup nor dig is installed on this system.${NC}"
                echo -e "${RED}Please install nslookup (bind-utils on AlmaLinux/RHEL, dnsutils on Ubuntu/Debian) or dig.${NC}"
                exit 1
            fi

            if command -v $TOOL dkfz.de &> /dev/null
            then
                echo "${GREEN}DNS lookup was successful ...${NC}"
            else
                echo ""
                echo "${RED}DNS lookup failed -> please check your servers DNS configuration ...${NC}"
                echo "${RED}You can test it with: '$TOOL dkfz.de'${NC}"
                echo ""
                exit 1
            fi
        fi

        set +e
        echo "${GREEN}Get DNS settings nmcli ...${NC}"
        DNS=$(( nmcli dev list || nmcli dev show ) 2>/dev/null | grep DNS |awk -F ' ' '{print $2}' | tr '\ ' ',' | sed 's/,$/\n/')

        if [ -z "$DNS" ]; then
            echo "${YELLOW} Trying resolvectl ...${NC}"
            DNS=$(resolvectl status |grep 'DNS Servers' | awk -F ': ' '{print $2}' | tr '\ ' ',' | sed 's/,$/\n/')
        fi

        if [ -z "$DNS" ]; then
            echo "${YELLOW} Trying systemd-resolve...${NC}"
            DNS=$(systemd-resolve --status |grep 'DNS Servers' | awk -F ': ' '{print $2}' | tr '\ ' ',' | sed 's/,$/\n/')
        fi

        if [ -z "$DNS" ]; then
            if [ "$OFFLINE_SNAPS" = "true" ]; then
                echo "${YELLOW}No DNS found, setting fallback DNS...${NC}"
                DNS="8.8.8.8,8.8.4.4"
            else
                echo "${RED}DNS lookup failed.${NC}"
                exit 1
            fi
        fi

        ## Format DNS to be a comma separated list of IP addresses without spaces and newlines
        DNS=$(echo -e $DNS | tr -s ' \n,' ',' | sed 's/,$/\n/')
        echo "${YELLOW}Identified DNS: $DNS ${NC}"

        set -e
    fi
}

function install_microk8s {
    if command -v microk8s &> /dev/null
    then
        echo ""
        echo "${GREEN}microk8s is already installed ...${NC}"
        echo "${GREEN}-> skipping installation ${NC}"
        echo ""
        echo ""
        echo "${GREEN}If you want to start-over use the --uninstall parameter first! ${NC}"
        echo ""
        echo ""
        exit 0
    else
        echo "${YELLOW}microk8s is not installed -> start installation ${NC}"
        dns_check

        if [ "$OFFLINE_SNAPS" = "true" ];then
            echo "${YELLOW} -> offline installation! ${NC}"

            echo "${YELLOW}Installing microk8s...${NC}"
            snap_path=$SCRIPT_DIR/microk8s.snap
            assert_path=$SCRIPT_DIR/microk8s.assert
            [ -f $snap_path ] && echo "${GREEN}$snap_path exists ... ${NC}" || (echo "${RED}$snap_path does not exist -> exit ${NC}" && exit 1)
            [ -f $assert_path ] && echo "${GREEN}$assert_path exists ... ${NC}" || (echo "${RED}$assert_path does not exist -> exit ${NC}" && exit 1)

            snap ack $assert_path
            snap install --classic $snap_path
            # A snap installed from a local file tracks no channel, so a later refresh would
            # jump to latest/stable - across Kubernetes minor versions, which microk8s does
            # not support. Pin the track the online install uses (sets the channel only, no
            # download and no restart).
            snap switch microk8s --channel=$DEFAULT_MICROK8S_VERSION \
                || echo "${YELLOW}WARNING: could not pin the microk8s snap channel -> a later 'snap refresh' may cross Kubernetes minor versions.${NC}"
            MICROK8S_BASE_IMAGES_TAR_PATH="$SCRIPT_DIR/microk8s_base_images.tar"
            echo "${YELLOW}Start Microk8s image import from $MICROK8S_BASE_IMAGES_TAR_PATH ... ${NC}"
            [ -f $MICROK8S_BASE_IMAGES_TAR_PATH ] && echo "${GREEN}MICROK8S_BASE_IMAGES_TAR exists ... ${NC}" || (echo "${RED}Images tar does not exist -> exit ${NC}" && exit 1)
            echo "${RED}This can take a long time! -> please be patient and wait. ${NC}"
            OFFLINE_IMAGE_PLATFORM=$(offline_image_platform)
            echo "${YELLOW}Importing Microk8s images for $OFFLINE_IMAGE_PLATFORM ... ${NC}"
            microk8s.ctr images import --platform "$OFFLINE_IMAGE_PLATFORM" "$MICROK8S_BASE_IMAGES_TAR_PATH"
            microk8s kubectl apply -f /var/snap/microk8s/current/args/cni-network/cni.yaml
            echo "${GREEN}Microk8s offline installation done!${NC}"
        else
            echo "${YELLOW}Installing microk8s v$DEFAULT_MICROK8S_VERSION ...${NC}"
            snap install microk8s --classic --channel=$DEFAULT_MICROK8S_VERSION
        fi

        echo "${YELLOW}Stopping microk8s for configuration ...${NC}"
        microk8s.stop

        set +e
        echo "${YELLOW}Enable node_port-range=80-32000 ...${NC}";
        insert_text "--service-node-port-range=80-32000" /var/snap/microk8s/current/args/kube-apiserver
        # NOTE: removed two previous insert_text lines:
        # --insecure-port=0 (does not exist anymore)
        # --runtime-config=admissionregistration.k8s.io/v1beta1=true (replaced v1beta1 with stable v1)

        echo "${YELLOW}Set limit of completed pods to 200 ...${NC}";
        insert_text "--terminated-pod-gc-threshold=200" /var/snap/microk8s/current/args/kube-controller-manager
        set -e

        echo "${YELLOW}Set vm.max_map_count=262144${NC}"
        sysctl -w vm.max_map_count=262144
        set +e
        insert_text "vm.max_map_count=262144" /etc/sysctl.conf
        set -e

        echo "${YELLOW}Reload systemct daemon ...${NC}"
        systemctl daemon-reload

        echo "${YELLOW}Set alias for kubectl: $USER_HOME/.bashrc ${NC}"
        set +e
        insert_text "alias kubectl=\"microk8s.kubectl\"" $USER_HOME/.bashrc
        set -e

        echo "${YELLOW}Set auto-completion for kubectl: $USER_HOME/.bashrc ${NC}"
        set +e
        insert_text "# microk8s.kubectl --help > /dev/null 2>&1 && source <(microk8s.kubectl completion bash)" $USER_HOME/.bashrc
        set -e

        if [ -n "${DOCKER_IO_USER:-}" ] && [ -n "${DOCKER_IO_PASSWORD:-}" ]; then
            echo "${YELLOW}Configuring Docker Hub credentials in containerd-template.toml ...${NC}"
            CONTAINERD_TEMPLATE="/var/snap/microk8s/current/args/containerd-template.toml"
            # Remove any previous Docker Hub auth block before writing a fresh one
            sed -i '/\[plugins\."io\.containerd\.grpc\.v1\.cri"\.registry\.configs\."registry-1\.docker\.io"\.auth\]/,/^$/d' "$CONTAINERD_TEMPLATE"
            cat >> "$CONTAINERD_TEMPLATE" << DOCKEREOF

[plugins."io.containerd.grpc.v1.cri".registry.configs."registry-1.docker.io".auth]
  username = "$DOCKER_IO_USER"
  password = "$DOCKER_IO_PASSWORD"
DOCKEREOF
        fi

        echo "${YELLOW}Starting microk8s${NC}"
        microk8s.start
        echo "${YELLOW}Wait until microk8s is ready ...${NC}"
        timeout 300 microk8s.status --wait-ready

        echo "${YELLOW}Enable microk8s RBAC ...${NC}"
        microk8s.enable rbac

        echo "${YELLOW}Enable microk8s DNS: '$DNS' ...${NC}"
        microk8s.enable dns:$DNS

        echo "${YELLOW}Waiting for DNS to be ready ...${NC}"
        microk8s.kubectl rollout status -n kube-system deployment coredns --timeout=120s

        echo "${YELLOW}Create dir: $USER_HOME/.kube ...${NC}"
        mkdir -p $USER_HOME/.kube

        echo "${YELLOW}Export Kube-Config to $USER_HOME/.kube/config ...${NC}"
        # Not printed: it holds the cluster admin's client key, and install output often ends up in logs.
        microk8s.kubectl config view --raw > $USER_HOME/.kube/config
        chmod 600 $USER_HOME/.kube/config

        echo "${YELLOW}Enable microk8s hostpath-storage ...${NC}"
        microk8s.enable hostpath-storage

        if [ "$REAL_USER" != "root" ]; then
            echo "${YELLOW} Setting non-root permissions ...${NC}"
            sudo usermod -a -G microk8s $REAL_USER
            sudo chown -f -R $REAL_USER $USER_HOME/.kube
        fi

        echo ""
        echo ""
        echo ""

        if [ "$REAL_USER" != "root" ]; then
            echo "${GREEN}           Installation successful.${NC}"
            echo "${GREEN}                 Please run:${NC}"
            echo ""
            echo "${RED}----->           newgrp microk8s           <-----${NC}"
            echo ""
            echo "${GREEN}           or reboot the system${NC}"
            echo ""
        fi
        echo ""
        echo "${GREEN}You can now continue with the platform deployment script.${NC}"
        echo ""
        echo ""
        echo ""
    fi
    echo ""
    echo "${GREEN} DONE ${NC}"
    echo ""
}

function uninstall {
    echo ""
    echo "${YELLOW}Uninstalling Helm ...${NC}"
    snap remove helm --purge && echo "${GREEN}DONE${NC}" || echo "${RED}########################  NOT SUCCESSFUL! ########################${NC}"

    echo "${YELLOW}Uninstalling microk8s ...${NC}"
    snap remove microk8s --purge && echo "${GREEN}DONE${NC}" || echo "${RED}########################  NOT SUCCESSFUL! ########################${NC}"
    echo ""
    echo ""
    echo "${YELLOW}UNINSTALLATION DONE ${NC}"
    echo ""
    echo ""

}

install_gpu_operator() {
  local script_dir="$1"

  if [[ -z "${script_dir}" ]]; then
    echo "install_gpu_operator: missing required argument: script_dir" >&2
    return 1
  fi

  # Constants
  local chart_name="gpu-operator"
  local chart_version="v25.10.0"
  local helm="/snap/bin/helm"
  local containerd_socket="/var/snap/microk8s/common/run/containerd.sock"
  local containerd_toml="/var/snap/microk8s/current/args/containerd-template.toml"

  local chart_path="${script_dir%/}/gpu-operator.tgz"

  if [[ ! -f "${chart_path}" ]]; then
    echo "install_gpu_operator: chart not found at ${chart_path}" >&2
    return 1
  fi

  # Match Python: only distinguish by presence of nvidia-smi (OSError equivalent)
  local driver
  if command -v nvidia-smi >/dev/null 2>&1; then
    driver="host"
  else
    driver="operator"
  fi

  local driver_enabled
  if [[ "${driver}" == "operator" ]]; then
    driver_enabled="true"
  else
    driver_enabled="false"
  fi

  # Feed JSON values to Helm via stdin (equivalent to -f - in the Python script)
  cat <<EOF | "${helm}" upgrade --install "${chart_name}" "${chart_path}" \
    --version="${chart_version}" \
    --create-namespace \
    --namespace="${chart_name}-resources" \
    -f -
{
  "operator": {
    "defaultRuntime": "containerd"
  },
  "cdi": {
    "enabled": false
  },
  "driver": {
    "enabled": "${driver_enabled}"
  },
  "toolkit": {
    "enabled": "true",
    "env": [
      { "name": "CONTAINERD_CONFIG", "value": "${containerd_toml}" },
      { "name": "CONTAINERD_SOCKET", "value": "${containerd_socket}" },
      { "name": "CONTAINERD_SET_AS_DEFAULT", "value": "1" }
    ]
  }
}
EOF
}


function init_colors {
    # set default values for the colors
    BOLD=""
    underline=""
    standout=""
    NC=""
    BLACK=""
    RED=""
    GREEN=""
    YELLOW=""
    BLUE=""
    MAGENTA=""
    CYAN=""
    WHITE=""
    # check if stdout is a terminal...
    if test -t 1; then
        # see if it supports colors...
        ncolors=$(tput colors)

        if test -n "$ncolors" && test $ncolors -ge 8; then
            BOLD="$(tput bold)"
            underline="$(tput smul)"
            standout="$(tput smso)"
            NC="$(tput sgr0)"
            BLACK="$(tput setaf 0)"
            RED="$(tput setaf 1)"
            GREEN="$(tput bold)$(tput setaf 2)"
            YELLOW="$(tput bold)$(tput setaf 3)"
            BLUE="$(tput bold)$(tput setaf 4)"
            MAGENTA="$(tput bold)$(tput setaf 5)"
            CYAN="$(tput bold)$(tput setaf 6)"
            WHITE="$(tput bold)$(tput setaf 7)"
        fi
    fi
}

function load_kaapana_config {
    ######################################################
    # Deployment configuration
    ######################################################

    # "": the local microk8s (default). Otherwise a context of the kubeconfig to deploy to, e.g. "external-rancher-cluster"
    KUBE_CONTEXT="${KUBE_CONTEXT:-}"
    select_target_cluster

    # dev-mode -> containers will always be re-downloaded after pod-restart
    DEV_MODE=true
    GPU_SUPPORT=false
    # Adjust enable nvidia command if using GPU Operator below v25.10.0+
    GPU_OPERATOR_VERSION="v25.10.0"
    PREFETCH_EXTENSIONS=false
    CHART_PATH=""
    NO_HOOKS=""
    AUTO_NO_HOOKS=false
    OFFLINE_MODE=false

    INSTANCE_UID=""
    SERVICES_NAMESPACE="services"
    ADMIN_NAMESPACE="admin"
    EXTENSIONS_NAMESPACE="extensions"
    PREFIX_ALL_NAMESPACES=false
    PUBLIC_PROJECT_ID="" # UUID of the initial "public" project (empty: random); its namespace is <PLATFORM_PREFIX>-project-<first 8 chars>
    EXTRA_MANAGED_NAMESPACES="" # comma-separated, in addition to the admin project and (with PUBLIC_PROJECT_ID) the public project namespace
    HELM_NAMESPACE="default" # with RESTRICTED_RBAC=true the admin namespace is used

    OIDC_CLIENT_SECRET=$(echo $RANDOM | md5sum | base64 | head -c 32)

    INCLUDE_REVERSE_PROXY=false
    MIGRATION_ENABLED=true

    ######################################################
    # Resource configurations
    ######################################################

    # Memory percentages for PACS, Airflow, and OpenSearch.
    PACS_PERCENT="30"
    AIRFLOW_PERCENT="50"
    OPENSEARCH_PERCENT="20"
    TOTAL_PERCENT=$((PACS_PERCENT + AIRFLOW_PERCENT + OPENSEARCH_PERCENT))

    # memory (MiB) and CPU cores Kaapana may use outside microk8s; default: the recommended server size
    KAAPANA_MEMORY_MB=131072
    KAAPANA_CPU_CORES=32
    if [ "$IS_MICROK8S" = true ]; then
        TOTAL_MEMORY=$(free -m | awk '/^Mem:/{print $2}')
        CPU_CORES=$(nproc)
    else
        TOTAL_MEMORY="$KAAPANA_MEMORY_MB"
        CPU_CORES="$KAAPANA_CPU_CORES"
    fi

    # Get allocatable RAM (70% of total free memory)
    ALLOCATABLE_MEMORY=$((TOTAL_MEMORY * 70 / 100))

    # Set max memory limits for components
    PACS_MEMORY_LIMIT=$((ALLOCATABLE_MEMORY * PACS_PERCENT / TOTAL_PERCENT))
    AIRFLOW_MEMORY_LIMIT=$((ALLOCATABLE_MEMORY * AIRFLOW_PERCENT / TOTAL_PERCENT))
    OPENSEARCH_MEMORY_LIMIT=$((ALLOCATABLE_MEMORY * OPENSEARCH_PERCENT / TOTAL_PERCENT))

    # Set memory min requests (1/3 of limit)
    PACS_MEMORY_REQUEST=$((PACS_MEMORY_LIMIT / 3))
    AIRFLOW_MEMORY_REQUEST=$((AIRFLOW_MEMORY_LIMIT / 3))
    OPENSEARCH_MEMORY_REQUEST=$((OPENSEARCH_MEMORY_LIMIT / 3))

    # LocalExecutor spawns one host process per task (no CPU isolation),
    # Capping at CPU_CORES/2 leaves headroom for platform services
    # (Keycloak, OpenSearch, k8s) and prevents OOM kills under heavy ingestion bursts.
    AIRFLOW_PARALLELISM=$((CPU_CORES / 2))
    # CPU limit for the scheduler pod (milliCores): cap all LocalExecutor task processes
    # at (parallelism + 2) cores, reserving the rest for OpenSearch, Keycloak, k8s, etc.
    AIRFLOW_CPU_LIMIT=$(( (CPU_CORES / 2 + 2) * 1000 ))
    AIRFLOW_CPU_REQUEST=2000

    ######################################################
    # Individual platform configuration
    ######################################################
    CREDENTIALS_MINIO_USERNAME="kaapanaminio"
    CREDENTIALS_MINIO_PASSWORD="Kaapana2020"

    GRAFANA_USERNAME="admin"
    GRAFANA_PASSWORD="admin"

    KEYCLOAK_ADMIN_USERNAME="admin"
    # KEYCLOAK_ADMIN_PASSWORD is resolved in the deploy function (see the password
    # block): a random password unless --set-keycloak-admin-password is given, in
    # which case the operator is prompted for one.
    SET_KEYCLOAK_ADMIN_PASSWORD=false

    FAST_DATA_DIR="/home/kaapana" # Directory on the server, where stateful application-data will be stored (databases, processing tmp data etc.)
    SLOW_DATA_DIR="/home/kaapana" # Directory on the server, where the DICOM images will be stored (can be slower)

    HTTP_PORT="80"      # -> has to be 80
    HTTPS_PORT="443"    # HTTPS port
    DICOM_PORT="11112"  # configure DICOM receiver port

    SMTP_HOST=""
    SMTP_PORT="0"
    EMAIL_ADDRESS_SENDER=""
    SMTP_USERNAME=""
    SMTP_PASSWORD=""

    # List the CIDRs of the site's LDAP or AD servers, separated by commas, e.g. "10.20.30.40/32".
    # Keycloak can only reach servers outside the cluster if they are listed here.
    KEYCLOAK_LDAP_EGRESS_CIDRS=""

    VERSION_IMAGE_COUNT="20"
    DEPLOYMENT_TIMESTAMP=`date  --iso-8601=seconds`
    MOUNT_POINTS_TO_MONITOR=""

    INSTANCE_NAME=""
    EXTERNAL_INGRESS="" # "" or "nginx" or "traefik": ingress controller in front of kaapana (traefik then isn't exposed via NodePort)
    EXTERNAL_INGRESS_NAMESPACE="kube-system" # namespace of that controller, the only one allowed to connect to oauth2-proxy; "": no restriction
    EXTERNAL_INGRESS_ANNOTATIONS='{}' # JSON annotations for oauth2-proxy's ingress and service; other controllers: see the docs

    # How the PACS identifies a patient: archive_default (dcm4chee's own behaviour),
    # patient_id_only, fixed_issuer or supplement_issuer; see the deployment guide in the docs.
    # Changing it needs --re-deploy and does not merge patients that were already split.
    PACS_PATIENT_ISSUER_POLICY="archive_default"
    # The local issuer written by fixed_issuer and supplement_issuer: 1-64 letters, digits,
    # space, dot, underscore or hyphen. It becomes part of every stored patient's identity.
    PACS_PATIENT_ISSUER_VALUE=""

    ######################################################
    # Login page branding (shown on the Keycloak login page)
    ######################################################
    LOGIN_HEADER="Kaapana"                              # bold title on the login page
    LOGIN_SUBHEADER="End-to-End medical image analysis" # muted line under the title
    LOGIN_NOTICE=""             # longer notice text (single line; basic HTML allowed)
    LOGIN_INSTITUTION_NAME=""   # alt text for the institution logo
    LOGIN_INSTITUTION_LOGO=""   # URL or "data:" URI of a logo shown next to the Kaapana logo

    ######################################################
    # Storage
    ######################################################
    STORAGE_PROVIDER="hostpath" # "hostpath" (microk8s), "longhorn" or "default" (existing storage class of the cluster)
    if [ "$STORAGE_PROVIDER" = "default" ]; then
        STORAGE_CLASS="" # STORAGE_PROVIDER="default" only: storage class to use, defaults to the cluster's default storage class
    fi
    VOLUME_SLOW_DATA="100Gi" # size of volumes in slow data dir (e.g. 100Gi or 100Ti)
    RESTRICTED_RBAC=false # no cluster-scoped rights (e.g. managed Rancher): no PriorityClasses/LimitRanges/ClusterRoles/CRDs, namespaces must exist
    NO_READ_WRITE_MANY_SUPPORT=false # storage only supports ReadWriteOnce: pods sharing volumes are scheduled on the same node
    API_SERVER_CIDR="10.0.0.0/8"
}

# Project namespaces known before deploying: the admin project and, if its id is set, the public project
function set_initial_project_namespaces {
    INITIAL_PROJECT_NAMESPACES="${PLATFORM_PREFIX}-project-admin"
    if [ -n "$PUBLIC_PROJECT_ID" ]; then
        PUBLIC_PROJECT_ID="${PUBLIC_PROJECT_ID,,}"
        if ! [[ "$PUBLIC_PROJECT_ID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
            echo -e "${RED}PUBLIC_PROJECT_ID '$PUBLIC_PROJECT_ID' is not a valid UUID.${NC}"
            exit 1
        fi
        INITIAL_PROJECT_NAMESPACES="$INITIAL_PROJECT_NAMESPACES ${PLATFORM_PREFIX}-project-${PUBLIC_PROJECT_ID:0:8}"
    fi
}

function apply_namespace_config {
    if [ "$PREFIX_ALL_NAMESPACES" = "true" ]; then
        get_platform_prefix
        ADMIN_NAMESPACE="${PLATFORM_PREFIX}-admin"
        SERVICES_NAMESPACE="${PLATFORM_PREFIX}-services"
        EXTENSIONS_NAMESPACE="${PLATFORM_PREFIX}-extensions"
    fi
    # without cluster-scoped rights the release can't go into a namespace outside of kaapana
    if [ "$RESTRICTED_RBAC" = "true" ]; then
        HELM_NAMESPACE="$ADMIN_NAMESPACE"
    fi
}

function delete_all_images_docker {
    while true; do
        read -e -p "Do you really want to remove all the Docker images from the system?" -i " no" yn
        case $yn in
            [Yy]* ) echo "${GREEN}Removing all images...${NC}" && docker system prune --volumes --all && echo "${GREEN}Done.${NC}"; break;;
            [Nn]* ) echo "${YELLOW}Images will be kept${NC}"; break;;
            * ) echo "Please answer yes or no.";;
        esac
    done
}

function delete_all_images_microk8s {
    while true; do
        read -e -p "Do you really want to remove all the container images from Microk8s?" -i " no" yn
        case $yn in
            [Yy]* ) echo "${GREEN}Removing all images...${NC}" && microk8s.ctr images ls | awk {'print $1'} | xargs microk8s.ctr images rm && echo "${GREEN}Done.${NC}"; break;;
            [Nn]* ) echo "${YELLOW}Images will be kept${NC}"; break;;
            * ) echo "Please answer yes or no.";;
        esac
    done
}

function get_domain {

    if [ -z ${DOMAIN+x} ]; then
        echo -e ""
        echo -e "${YELLOW}Get Server IP ...${NC}";
        SERVER_IP=$(hostname -I | awk -F ' ' '{print $1}')
        echo -e "${YELLOW}SERVER_IP: $SERVER_IP${NC}";
        echo -e "${YELLOW}NS lookup DOMAIN ...${NC}";
        # get nslookup result, use || true to ensure script doesn't exit immediately is cmd fails
        NSLOOKUP_RESULT=$(nslookup "$SERVER_IP" || true)
        if [[ -z "$NSLOOKUP_RESULT" || "$NSLOOKUP_RESULT" == *"server can't find"* ]]; then
            echo -e "NS lookup failed, could not determine DOMAIN from SERVER_IP. Run the script with explicit domain name: ./kaapanactl.sh deploy --domain <domain-name>"
            exit 1
        fi
        DOMAIN=$(echo "$NSLOOKUP_RESULT" | head -n 1 | awk -F '= ' '{print $2}')
        DOMAIN=${DOMAIN%.*}
        echo -e "${YELLOW}DOMAIN: $DOMAIN${NC}";
    else
        echo -e "${GREEN}Server domain (FQDN): $DOMAIN ${NC}" > /dev/stderr;
    fi

    if [ ! "$QUIET" = "true" ];then
        echo -e ""
        echo -e "${YELLOW}Please enter the domain (FQDN) of the server.${NC}" > /dev/stderr;
        echo -e "${YELLOW}The suggestion could be incorrect!${NC}" > /dev/stderr;
        echo -e "${YELLOW}The IP address should work as well (not recommended - will not work with valid certificates.)${NC}" > /dev/stderr;
        read -e -p "**** server domain (FQDN): " -i "$DOMAIN" DOMAIN
    else
        echo -e "${GREEN}QUIET: true -> DOMAIN: $DOMAIN ${NC}" > /dev/stderr;
    fi

    if [ -z "$DOMAIN" ]; then
        echo -e "${RED}DOMAIN not set!";  > /dev/stderr;
        echo -e "Please restart the process. ${NC}";  > /dev/stderr;
        exit 1
    else
        echo -e "${GREEN}Server domain (FQDN): $DOMAIN ${NC}" > /dev/stderr;
    fi
}

# Nothing may install releases while they are being uninstalled. kube-helm - the installer behind
# preinstall, auto-launch and the extension store - is part of the admin chart and would otherwise
# keep creating releases behind the snapshot the undeploy acts on, until its own release happens to
# go. Stopping it first is what makes "no release left" a meaningful check at the end.
function stop_platform_installer {
    echo -e "${YELLOW}Stopping the extension installer (kube-helm) ...${NC}"
    # Foreground cascade: --wait then also waits until the job's pod is gone.
    $KUBECTL_EXECUTABLE -n "$ADMIN_NAMESPACE" delete job init-extensions --ignore-not-found --cascade=foreground --wait=true >/dev/null 2>&1 || true
    if $KUBECTL_EXECUTABLE -n "$ADMIN_NAMESPACE" get deployment kube-helm-deployment >/dev/null 2>&1; then
        $KUBECTL_EXECUTABLE -n "$ADMIN_NAMESPACE" scale deployment kube-helm-deployment --replicas=0 >/dev/null 2>&1 || true
        $KUBECTL_EXECUTABLE -n "$ADMIN_NAMESPACE" wait --for=delete pod -l app.kubernetes.io/name=kube-helm --timeout=60s >/dev/null 2>&1 || true
    fi
}

# Releases in 'uninstalling' in the platform's helm namespaces, one "namespace/release" per line.
function list_uninstalling_releases {
    local namespace
    for namespace in $ADMIN_NAMESPACE $HELM_NAMESPACE; do
        $HELM_EXECUTABLE -n "$namespace" ls --uninstalling --short 2>/dev/null | sed "s|^|${namespace}/|" || true
    done
}

function delete_deployment {
    require_microk8s_kubeconfig || return 1

    if [ -z "${PLATFORM_PREFIX:-}" ]; then
        if get_platform_prefix_from_release; then
            validate_platform_prefix
        else
            echo -e "${YELLOW}Could not determine PLATFORM_PREFIX from the releases in namespace '$HELM_NAMESPACE'; project namespace cleanup will be skipped.${NC}"
        fi
    fi

    local project_namespaces=""
    if [ "$RESTRICTED_RBAC" = "true" ]; then
        project_namespaces=$($HELM_EXECUTABLE -n "$HELM_NAMESPACE" ls --deployed --failed --pending --superseded --uninstalling -o json 2>/dev/null \
            | jq -r '.[] | select(.chart | startswith("project-namespace-")) | .name' || true)
    fi

    echo -e "${YELLOW}Undeploy releases${NC}"
    local failed=0
    local namespace
    local helm_status_flags="--deployed --failed --pending --superseded --uninstalling"

    # Per-release uninstall budget. Hooks run inside it, so on a stuck hook this is also how long
    # the undeploy blocks on that one release.
    HELM_UNINSTALL_TIMEOUT="${HELM_UNINSTALL_TIMEOUT:-5m30s}"
    # --ignore-not-found (Helm >= 3.13, so probed): a release removed by another helm client between
    # `helm ls` and its uninstall is not a failure. Older Helm 3 behaves as before.
    local ignore_not_found=""
    if $HELM_EXECUTABLE uninstall --help 2>/dev/null | grep -q -- '--ignore-not-found'; then
        ignore_not_found="--ignore-not-found"
    fi

    stop_platform_installer

    # Normal undeploy: uninstall all releases in parallel, hooks included unless --no-hooks is set.
    for namespace in $ADMIN_NAMESPACE $HELM_NAMESPACE; do
        if ! $HELM_EXECUTABLE -n "$namespace" ls $helm_status_flags | awk 'NR > 1 { print  "-n "$2, $1}' \
            | xargs -r -P 0 -I % sh -c "$HELM_EXECUTABLE uninstall ${NO_HOOKS} ${ignore_not_found} --timeout ${HELM_UNINSTALL_TIMEOUT} % 2>&1"; then
            failed=1
        fi
    done

    # Helm has no controller: a release still in 'uninstalling' now stays that way until another
    # helm uninstall acts on it - its hooks failed or timed out in this run. --auto-no-hooks retries
    # those, and only those, without hooks; otherwise they are reported below.
    local stuck_releases
    stuck_releases="$(list_uninstalling_releases)"
    if [ -n "$stuck_releases" ] && [ "$AUTO_NO_HOOKS" != "true" ]; then
        echo -e "${RED}Releases stuck in 'uninstalling': $(echo $stuck_releases)${NC}"
    fi
    if [ -n "$stuck_releases" ] && [ "$AUTO_NO_HOOKS" = "true" ]; then
        echo -e "${YELLOW}Retrying releases stuck in 'uninstalling' with --no-hooks: $(echo $stuck_releases)${NC}"
        for namespace in $ADMIN_NAMESPACE $HELM_NAMESPACE; do
            if ! $HELM_EXECUTABLE -n "$namespace" ls --uninstalling | awk 'NR > 1 { print  "-n "$2, $1}' \
                | xargs -r -P 0 -I % sh -c "$HELM_EXECUTABLE uninstall --no-hooks ${ignore_not_found} --timeout 60s % 2>&1"; then
                failed=1
            fi
        done
    fi

    # From here on only pods still change on their own: wait for the terminating ones.
    echo -e "${YELLOW}Waiting until everything is terminated ...${NC}"
    WAIT_UNINSTALL_COUNT=100
    for idx in $(seq 0 $WAIT_UNINSTALL_COUNT)
    do
        sleep 3
        if [ "$RESTRICTED_RBAC" = "true" ]; then
            # Without cluster-wide rights only Kaapana's namespaces can be listed
            TERMINATING_PODS=""
            for namespace in $EXTENSIONS_NAMESPACE $SERVICES_NAMESPACE $ADMIN_NAMESPACE $project_namespaces; do
                TERMINATING_PODS="$TERMINATING_PODS $($KUBECTL_EXECUTABLE get pods -n "$namespace" --no-headers 2>/dev/null | awk -v ns="$namespace" '$3 == "Terminating" {print ns "/" $1}' | tr '\n' ' ' || true)"
            done
            TERMINATING_PODS=$(echo $TERMINATING_PODS)
        # Under set -e/pipefail a failing kubectl would end the undeploy silently; retry instead.
        elif ! TERMINATING_PODS=$($KUBECTL_EXECUTABLE get pods --all-namespaces --no-headers 2>/dev/null | awk '$4 == "Terminating" { print $1 "/" $2 }'); then
            echo -e "${YELLOW}Could not list pods, retrying ...${NC}"
            continue
        fi
        echo -e ""
        if [ -z "$TERMINATING_PODS" ]; then
            break
        fi
        echo -e "${YELLOW}Waiting for terminating pods: $TERMINATING_PODS ${NC}"
    done

    echo -e "${YELLOW}Cleaning up orphaned pods in Kubernetes namespaces ...${NC}"

    # Clean SERVICES_NAMESPACE
    if $KUBECTL_EXECUTABLE get namespace $SERVICES_NAMESPACE &>/dev/null; then
        echo "Deleting all pods in $SERVICES_NAMESPACE"
        $KUBECTL_EXECUTABLE delete pods --all -n $SERVICES_NAMESPACE --grace-period=0 --force 2>/dev/null || true
    fi

    # Clean all project-* namespaces when the platform prefix is known.
    if [ "$RESTRICTED_RBAC" = "true" ]; then
        for ns in $project_namespaces; do
            echo "Deleting all pods in $ns"
            $KUBECTL_EXECUTABLE delete pods --all -n $ns --grace-period=0 --force 2>/dev/null || true
        done
    elif [ -n "${PLATFORM_PREFIX:-}" ]; then
        PROJECT_NAMESPACES=$($KUBECTL_EXECUTABLE get namespaces --no-headers -o custom-columns=NAME:.metadata.name | grep "^${PLATFORM_PREFIX}-project-" || true)
        for ns in $PROJECT_NAMESPACES; do
            echo "Deleting all pods in $ns"
            $KUBECTL_EXECUTABLE delete pods --all -n $ns --grace-period=0 --force 2>/dev/null || true
        done
    else
        echo "${YELLOW}Skipping project namespace pod cleanup because PLATFORM_PREFIX is not set.${NC}"
    fi

    # Final state report:
    local pods_still_terminating=0
    if [ "$idx" -eq "$WAIT_UNINSTALL_COUNT" ]; then
        pods_still_terminating=1
    fi

    # Collect every release Helm still knows about and print them as "namespace/release (status)",
    # with "<unknown>" as the fallback when helm ls fails.
    local remaining_releases=""
    local namespace_releases
    for namespace in $ADMIN_NAMESPACE $HELM_NAMESPACE; do
        if namespace_releases=$($HELM_EXECUTABLE -n "$namespace" ls -o json $helm_status_flags | jq -r '[.[] | "\(.namespace)/\(.name) (\(.status))"] | join(" ")'); then
            if [ -n "$namespace_releases" ]; then
                remaining_releases="${remaining_releases}${namespace_releases} "
            fi
        else
            echo "${RED}Could not check remaining Helm releases in namespace $namespace.${NC}"
            remaining_releases="${remaining_releases}${namespace}/<unknown> "
        fi
    done

    if [ "$failed" -ne 0 ] || [ -n "$remaining_releases" ] || [ "$pods_still_terminating" -ne 0 ]; then
        echo "${RED}Undeployment did not finish cleanly.${NC}"
        if [ "$pods_still_terminating" -ne 0 ]; then
            echo "${RED}Some pods were still terminating when the wait ran out: $(echo $TERMINATING_PODS)${NC}"
            echo "${RED}Please check manually that nothing is left before redeploying: kubectl get pods -A${NC}"
        fi
        if [[ "$remaining_releases" == *"<unknown>"* ]]; then
            echo "${RED}Error while checking Helm releases. Run 'helm ls -A' manually to diagnose, then re-run './kaapanactl.sh deploy --undeploy'.${NC}"
        elif [ -n "$remaining_releases" ]; then
            echo "${RED}Helm releases remain: ${remaining_releases}${NC}"
            echo "${RED}Re-run './kaapanactl.sh deploy --undeploy' first: it uninstalls these with their hooks, including releases in 'uninstalling'.${NC}"
            echo "${RED}If a release stays 'uninstalling', './kaapanactl.sh deploy --auto-no-hooks --undeploy' forces only those (skips their hooks); './kaapanactl.sh deploy --no-hooks' purges everything without hooks.${NC}"
        elif [ "$failed" -ne 0 ]; then
            echo "${RED}Some helm uninstalls reported errors (see above).${NC}"
        fi
        if [ "$AUTO_NO_HOOKS" = "true" ] && [ -n "$stuck_releases" ]; then
            echo "${RED}--auto-no-hooks removed $(echo $stuck_releases) without running their hooks, leftovers are possible.${NC}"
        fi
        exit 1
    fi


    echo -e "${YELLOW}Note: Kubernetes garbage collection may still be cleaning up remaining objects (e.g. Pods, ReplicaSets, Jobs) in the background.${NC}"
    echo -e "${YELLOW}Please wait until no resources are left before re-deploying the platform. Resources in namespaces default and kube-system are supposed to persist.${NC}"
    echo -e "${YELLOW}You can check the progress with:${NC}"
    echo -e "${YELLOW}watch $KUBE get all -A${NC}"
    echo -e "${GREEN}####################################  UNDEPLOYMENT DONE  ############################################${NC}"
}

function nuke_pods {
    for namespace in $EXTENSIONS_NAMESPACE $SERVICES_NAMESPACE $ADMIN_NAMESPACE $HELM_NAMESPACE; do
        echo "${RED}Deleting all pods from namespaces: $namespace ...${NC}";
        for mypod in $($KUBE get pods -n $namespace -o jsonpath="{.items[*].metadata.name}");
        do
            echo "${RED}Deleting: $mypod ${NC}";
            $KUBE delete pod -n $namespace $mypod --grace-period=0 --force
        done
    done
}

function clean_up_kubernetes {
    # for n in $EXTENSIONS_NAMESPACE; # $HELM_NAMESPACE;
    # do
    #     echo "${YELLOW}Deleting namespace ${n} with all its resources ${NC}"
    #     $KUBE delete --ignore-not-found namespace $n
    # done
    echo "${YELLOW}Deleting all deployments in namespace default ${NC}"
    $KUBE delete deployments --all
    echo "${YELLOW}Deleting all jobs in namespace default ${NC}"
    $KUBE delete jobs --all
    echo "${YELLOW}Removing remove-secret job${NC}"
    $KUBE -n $SERVICES_NAMESPACE delete job --ignore-not-found remove-secret
    #echo "${YELLOW}Removing all volumes in kubernetes ${NC}"
    #$KUBE delete volumes -A --all
}

function import_container_images_tar {
    echo "${RED}Importing the images from the tar, this might take a long time -> please be patient and wait.${NC}"
    microk8s.ctr images import --platform "$(detect_target_image_platform)" "$TAR_PATH"
    echo "${GREEN}Finished image upload! You should now be able to deploy the platform by specifying the chart path.${NC}"
}

function run_migration_chart() {
    local FROM_VERSION="$1"
    local TO_VERSION="$2"

    # Under another release name, helm would refuse the platform's objects only
    # after the migration, and a retry would migrate again.
    local admin_owner
    admin_owner=$($KUBECTL_EXECUTABLE get namespace "$ADMIN_NAMESPACE" \
        -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}' 2>/dev/null || true)
    if [[ -n "$admin_owner" && "$admin_owner" != "$HELM_RELEASE_NAME" ]]; then
        echo -e "${RED}The platform belongs to release '$admin_owner', not '$HELM_RELEASE_NAME'. Not migrating.${NC}"
        exit 1
    fi

    echo -e "${YELLOW}Deploying migration chart: $FROM_VERSION -> $TO_VERSION${NC}"

    WORKDIR=$(mktemp -d)
    tar -xzf "$CHART_PATH" -C "$WORKDIR"

    MIGRATION_CHART_PATH="$WORKDIR/$PLATFORM_NAME/charts/migration-chart"
    if [[ ! -d "$MIGRATION_CHART_PATH" ]]; then
        echo -e "${RED}Migration chart not found inside chart package!${NC}"
        exit 1
    fi

    # Build helm command with optional --plain-http flag
    HELM_CMD="$HELM_EXECUTABLE -n $HELM_NAMESPACE upgrade --install"
    if [ "$PLAIN_HTTP" = true ]; then
        HELM_CMD="$HELM_CMD --plain-http"
    fi

    $HELM_CMD kaapana-migration "$MIGRATION_CHART_PATH" \
        --set-string global.credentials_registry_username="$CONTAINER_REGISTRY_USERNAME" \
        --set-string global.credentials_registry_password="$CONTAINER_REGISTRY_PASSWORD" \
        --set-string global.fast_data_dir="$FAST_DATA_DIR" \
        --set-string global.slow_data_dir="$SLOW_DATA_DIR" \
        --set-string global.storage_provider="$STORAGE_PROVIDER" \
        --set-string global.storage_class_slow="$STORAGE_CLASS_SLOW" \
        --set-string global.storage_class_fast="$STORAGE_CLASS_FAST" \
        --set-string global.storage_class_workflow="$STORAGE_CLASS_WORKFLOW" \
        --set-string global.services_namespace="$SERVICES_NAMESPACE" \
        --set-string global.admin_namespace="$ADMIN_NAMESPACE" \
        --set-string global.platform_prefix="$PLATFORM_PREFIX" \
        --set-string global.pull_policy_images="$PULL_POLICY_IMAGES" \
        --set-string global.registry_url="$CONTAINER_REGISTRY_URL" \
        --set-string global.kaapana_build_version="$PLATFORM_VERSION" \
        --set-string global.volume_slow_data="$VOLUME_SLOW_DATA"\
        --set-string global.from_version="$FROM_VERSION" \
        --set-string global.to_version="$TO_VERSION"

    # Wait for migration job to finish
    local JOB_NAME="migration"
    local NAMESPACE="migration"
    local TIMEOUT=600
    local INTERVAL=5
    local ELAPSED=0

    cleanup() {
        echo -e "${YELLOW}Cleaning up migration helm chart...${NC}"
        $HELM_EXECUTABLE uninstall "kaapana-migration" -n "$HELM_NAMESPACE" || true
    }

    echo -e "${YELLOW}Waiting for migration job $JOB_NAME to complete...${NC}"
        while true; do
        local SUCCEEDED=$($KUBE get job "$JOB_NAME" -n "$NAMESPACE" -o jsonpath='{.status.succeeded}')
        local FAILED=$($KUBE get job "$JOB_NAME" -n "$NAMESPACE" -o jsonpath='{.status.failed}')

        if [[ "${SUCCEEDED:-0}" -ge 1 ]]; then
            echo -e "${GREEN}Migration job completed successfully!${NC}"
            # Migration kept the old keycloak realm but not the new kaapana-admin client.
            # Tell the keycloak chart to create that client (its migration init container).
            # Then the bootstrap job can log in without the old admin password, which we no longer require.
            KEYCLOAK_MIGRATION_BOOTSTRAP=true
            PODS=$($KUBE get pods -n "$NAMESPACE" -l job-name="$JOB_NAME" -o name)
            for pod in $PODS; do
                $KUBE logs "$pod" -n "$NAMESPACE"
            done
            cleanup
            break
        elif [[ "${FAILED:-0}" -ge 1 ]]; then
            VERSION_STATUS=""
            # Safely read the status from the version file
            if [ -f "$FAST_DATA_DIR/.version" ]; then
                VERSION_STATUS=$(cat "$FAST_DATA_DIR/.version")
            fi

            if [[ "$VERSION_STATUS" == *"- fresh deploy and redeploy-needed"* ]]; then
                echo -e "\n${YELLOW}================================================================${NC}"
                echo -e "${YELLOW}🚨 MIGRATION PAUSED: FRESH DEPLOYMENT REQUIRED 🚨${NC}"
                echo -e "${YELLOW}================================================================${NC}"
                echo "The existing PVCs are not configured for migration."
                echo "1. Complete the current deployment (let the platform fully start)."
                echo "2. Once the platform is functional, run the deployment script again."
                echo -e "\nDo you want to proceed with the required steps (Y/n) or start fresh (F)? [Y/n/F]"
                read -r USER_CHOICE

                case "$USER_CHOICE" in
                    [Yy]* )
                        echo "Continuing with the required redeployment path. Please run the script again after the initial deploy."
                        exit 0 # Exit successfully, but signal a partial completion/pause.
                        ;;
                    [Ff]* )
                        echo "Starting fresh. The data folder flag will be removed."
                        # Remove the flag, allowing the next deployment to proceed without migration attempts
                        if [ -f "$FAST_DATA_DIR/.version" ]; then
                            sed -i '' '/- fresh deploy and redeploy-needed/d' "$FAST_DATA_DIR/.version" 2>/dev/null || \
                            sed -i '/- fresh deploy and redeploy-needed/d' "$FAST_DATA_DIR/.version" # Linux/GNU sed fallback
                        fi
                        exit 0 # Exit successfully, allowing the main deploy to continue as a fresh install.
                        ;;
                    * )
                        echo "Exiting without changes. Please run the script again when ready."
                        exit 1
                        ;;
                esac
            else
                echo -e "${RED}Migration job failed!${NC}"
                PODS=$($KUBE get pods -n "$NAMESPACE" -l job-name="$JOB_NAME" -o name)
                for pod in $PODS; do
                    $KUBE logs "$pod" -n "$NAMESPACE"
                done

                POD=$($KUBE get pods -n "$NAMESPACE" -l job-name="$JOB_NAME" -o jsonpath='{.items[*].metadata.name}')
                $KUBE logs "$POD" -n "$NAMESPACE"
                cleanup
                exit 1
            fi
       fi

        sleep "$INTERVAL"
        ELAPSED=$((ELAPSED + INTERVAL))
        if [[ $ELAPSED -ge $TIMEOUT ]]; then
            echo -e "${RED}Migration job did not complete within ${TIMEOUT}s${NC}"
            exit 1
        fi
    done
}

function prompt_user_backup() {
    # # ------------------------------------------------------------------
    # # Experimental migration warning for < 0.6.1
    # # ------------------------------------------------------------------

    # # Extract numeric parts, default missing patch to 0
    # IFS='.' read -r P_MAJOR P_MINOR P_PATCH <<<"$PLATFORM_VERSION"
    # P_PATCH=${P_PATCH:-0}

    # if [[ "$P_MAJOR" -eq 0 && "$P_MINOR" -eq 6 && "$P_PATCH" -lt 1 ]]; then
    #     echo
    #     echo "${RED}╔════════════════════════════════════════════════════════════════════╗${NC}"
    #     echo "${RED}║                        ⚠️  EXPERIMENTAL MIGRATION                  ║${NC}"
    #     echo "${RED}║                                                                    ║${NC}"
    #     echo "${RED}║ You are migrating to Kaapana ${PLATFORM_VERSION}.                  ║${NC}"
    #     echo "${RED}║                                                                    ║${NC}"
    #     echo "${RED}║ Migration versions < 0.6.1 are HIGHLY EXPERIMENTAL.                ║${NC}"
    #     echo "${RED}║                                                                    ║${NC}"
    #     echo "${RED}║ - Data loss is possible                                            ║${NC}"
    #     echo "${RED}║ - Rollback may NOT be possible                                     ║${NC}"
    #     echo "${RED}║ - Production use is NOT recommended                                ║${NC}"
    #     echo "${RED}║                                                                    ║${NC}"
    #     echo "${RED}║ Type 'I UNDERSTAND' to continue, anything else to abort.           ║${NC}"
    #     echo "${RED}╚════════════════════════════════════════════════════════════════════╝${NC}"
    #     echo

    #     read -p "Confirmation: " confirm
    #     if [[ "$confirm" != "I UNDERSTAND" ]]; then
    #         echo "${RED}Aborting migration.${NC}"
    #         exit 1
    #     fi
    # fi
    echo -e "${YELLOW}Please BACKUP your data directory first${NC}"
    echo "   cp -a $FAST_DATA_DIR /path/to/fast/backup"
    echo "   cp -a $SLOW_DATA_DIR /path/to/slow/backup"
    echo
    if [ "${QUIET:-false}" = true ]; then
        echo "Quiet mode: proceeding with migration (use --no-migration to skip)."
        return 0
    fi
    while true; do
        read -p "Proceed with migration? (yes/no/skip): " answer
        case "$answer" in
            [Yy][Ee][Ss]|[Yy])
                echo "✅ Proceeding with migration..."
                return 0
                ;;
            [Nn][Oo]|[Nn])
                echo "❌ Aborting migration."
                exit 1
                ;;
            [Ss][Kk][Ii][Pp]|[Ss])
                echo "⚠️  Skipping migration - continuing without migration."
                return 1
                ;;
            *)
                echo "Please type 'yes', 'no', or 'skip'."
                ;;
        esac
    done
}

function setup_storage_provider() {
    echo "Checking for storage provider: ${STORAGE_PROVIDER}"

    is_provider_installed=false

    case "${STORAGE_PROVIDER}" in
      "driver.longhorn.io"|"longhorn")
        # Check Longhorn CSI driver
        if $KUBE get csidriver driver.longhorn.io &>/dev/null; then
          is_provider_installed=true
        fi
        STORAGE_PROVIDER="driver.longhorn.io"
        ;;

      "microk8s.io/hostpath"|"hostpath"|"microk8s")
        # Check hostpath storage class
        if $KUBE get storageclass | grep -q "microk8s-hostpath"; then
          is_provider_installed=true
        fi
        STORAGE_PROVIDER="microk8s.io/hostpath"
        ;;
      "default")
        if [ -n "${STORAGE_CLASS:-}" ]; then
            DEFAULT_SC="$STORAGE_CLASS"
        else
            DEFAULT_SC=$($KUBE get sc -o jsonpath='{.items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")].metadata.name}')
            if [ "$(wc -w <<< "$DEFAULT_SC")" -gt 1 ]; then
                echo "ERROR: Several default storage classes found ($DEFAULT_SC), set STORAGE_CLASS to one of them."
                exit 1
            fi
        fi
        if [ -n "$DEFAULT_SC" ] && $KUBE get sc "$DEFAULT_SC" &>/dev/null; then
            echo "Using storage class: ${DEFAULT_SC}"
            is_provider_installed=true
        else
            echo "ERROR: Storage class '${DEFAULT_SC}' not found (no default storage class and STORAGE_CLASS not set?)."
        fi
        ;;


      *)
        echo "ERROR: Unknown storage provider '${STORAGE_PROVIDER}'."
        echo "Supported providers: microk8s.io/hostpath, longhorn, default"
        exit 1
        ;;
    esac

    if [ "$is_provider_installed" = false ]; then
      echo "ERROR: Storage provider '${STORAGE_PROVIDER}' is not installed in the cluster."
      echo "Please install it before proceeding."
      echo "Example: microk8s enable hostpath-storage   or   helm install longhorn longhorn/longhorn ..."
      exit 1
    fi

    echo "✅ Storage provider '${STORAGE_PROVIDER}' found."
    STORAGE_NODE="storage"
    REPLICA_COUNT=1
    if [ "$IS_MICROK8S" = true ]; then
        MAIN_NODE_NAME=$($KUBE get pods -n kube-system -o jsonpath='{.items[0].spec.nodeName}')
        echo "Main node is $MAIN_NODE_NAME"
    else
        MAIN_NODE_NAME=$($KUBE get nodes -o jsonpath='{.items[0].metadata.name}')
        echo "Main node is $MAIN_NODE_NAME"
    fi

    # --- Set storage classes based on provider ---
    case "${STORAGE_PROVIDER}" in
      "microk8s.io/hostpath")
        STORAGE_CLASS_SLOW="kaapana-hostpath-slow-data-dir"
        STORAGE_CLASS_FAST="kaapana-hostpath-fast-data-dir"
        STORAGE_CLASS_WORKFLOW="kaapana-hostpath-fast-data-dir"
        if [ -z "${VOLUME_SLOW_DATA}" ]; then
            VOLUME_SLOW_DATA="10Gi"
        fi
        $KUBE label nodes "$MAIN_NODE_NAME" "kaapana.io/node"="$STORAGE_NODE" --overwrite
        ;;
    "default")
        STORAGE_CLASS_SLOW="$DEFAULT_SC"
        STORAGE_CLASS_FAST="$DEFAULT_SC"
        STORAGE_CLASS_WORKFLOW="$DEFAULT_SC"
        if [ -z "${VOLUME_SLOW_DATA}" ]; then
            echo "VOLUME_SLOW_DATA must be set for the default storage provider."
            exit 1
        fi

        STORAGE_NODE=""
        ;;
      "driver.longhorn.io")
        STORAGE_CLASS_SLOW="kaapana-longhorn-slow-data"
        STORAGE_CLASS_FAST="kaapana-longhorn-fast-db"
        STORAGE_CLASS_WORKFLOW="kaapana-longhorn-fast-workflow"

        if [ -z "${VOLUME_SLOW_DATA}" ]; then
            echo "${VOLUME_SLOW_DATA}" must be set for Longhorn storage provider.
            exit 1
        fi


        $KUBE label nodes "$MAIN_NODE_NAME" "kaapana.io/node"="$STORAGE_NODE" --overwrite

        FSID_DEFAULT=$(stat -fc %i /var/lib/longhorn)
        FSID_FAST=$(stat -fc %i "$(dirname "${FAST_DATA_DIR}")")
        FSID_SLOW=$(stat -fc %i "$(dirname "${SLOW_DATA_DIR}")")

        PATCH_DISKS="{}"
        DISK_NAME_FAST=""

        # FAST_DATA_DIR
        if [[ "$FSID_FAST" == "$FSID_DEFAULT" ]]; then
            echo "⚠️ fast-data shares filesystem with default Longhorn disk."
            PATCH_DISKS=$(jq ".disks.\"default-disk-${FSID_DEFAULT}\".tags += [\"fast-data\"]" <<< "$PATCH_DISKS")
            DISK_NAME_FAST="default-disk-${FSID_DEFAULT}"
        else
            PATCH_DISKS=$(jq ".disks.\"fast-data\" = {\"path\": \"${FAST_DATA_DIR}\", \"allowScheduling\": true, \"tags\": [\"fast-data\"]}" <<< "$PATCH_DISKS")
            DISK_NAME_FAST="fast-data"
        fi

        # SLOW_DATA_DIR
        if [[ "$FSID_SLOW" == "$FSID_FAST" ]]; then
            echo "⚠️ slow-data shares filesystem with fast-data."
            PATCH_DISKS=$(jq ".disks.\"$DISK_NAME_FAST\".tags += [\"slow-data\"]" <<< "$PATCH_DISKS")
        elif [[ "$FSID_SLOW" == "$FSID_DEFAULT" ]]; then
            echo "⚠️ slow-data shares filesystem with default Longhorn disk."
            PATCH_DISKS=$(jq ".disks.\"default-disk-${FSID_DEFAULT}\".tags += [\"slow-data\"]" <<< "$PATCH_DISKS")
        else
            PATCH_DISKS=$(jq ".disks.\"slow-data\" = {\"path\": \"${SLOW_DATA_DIR}\", \"allowScheduling\": true, \"tags\": [\"slow-data\"]}" <<< "$PATCH_DISKS")
        fi

        # Apply the patch
        $KUBE patch node.longhorn.io "${MAIN_NODE_NAME}" -n longhorn-system --type merge -p "{\"spec\":$PATCH_DISKS}"

        if [[ $? -ne 0 ]]; then
            echo "❌ Failed to patch disks for ${MAIN_NODE_NAME}"
            exit 1
        fi
        echo "✅ Patched disks for ${MAIN_NODE_NAME}"

        echo "Patching Longhorn settings for overprovisioning and minimal free space..."

        # Allow thin provisioning (10× real capacity)
        if [ "${DEV_MODE,,}" == "true" ]; then
            THIN_PROVISIONING="1000"
        else
            THIN_PROVISIONING="1000000"
        fi

        $KUBE -n longhorn-system patch setting storage-over-provisioning-percentage \
        --type=merge -p "{\"value\":\"${THIN_PROVISIONING}\"}"

        # Allow scheduling even when less than 5% disk space is free
        $KUBE -n longhorn-system patch setting storage-minimal-available-percentage \
          --type=merge -p '{"value":"5"}'

        echo "✅ Longhorn overprovisioning settings applied successfully."

        # Detect how many Longhorn nodes are schedulable
        SCHEDULABLE_NODES=$($KUBE -n longhorn-system get node.longhorn.io \
        -o jsonpath='{range .items[?(@.spec.allowScheduling==true)]}{.metadata.name}{"\n"}{end}' | wc -l)

        # Determine replica count based on node count
        if (( SCHEDULABLE_NODES > 1 )); then
            REPLICA_COUNT=2
        fi
        ;;
    esac
}

function migrate() {
    if [ "$IS_MICROK8S" != true ]; then
        echo "${YELLOW}Not a local microk8s cluster: skipping the version check and migration (version file not on this machine).${NC}"
        return
    fi
    VERSION_FILE="$FAST_DATA_DIR/version"

    echo "${YELLOW}Checking ${VERSION_FILE} status...${NC}"

    if [[ ! -d "$FAST_DATA_DIR" || -z "$(ls -A "$FAST_DATA_DIR" 2>/dev/null)" ]]; then
        echo "${GREEN}Fresh installation detected.${NC}"
        echo "${GREEN}Skipping migration for fresh installation. Version file will be created during deployment.${NC}"

    elif [[ -f "$VERSION_FILE" ]]; then
        CURRENT_VERSION=$(cat "$VERSION_FILE")
        echo "${GREEN}Found version: $CURRENT_VERSION${NC}"
        echo "${GREEN}Target version: $PLATFORM_VERSION${NC}"

        # Extract major.minor (ignore patch and build metadata)
        CURRENT_MAJOR_MINOR=$(echo "$CURRENT_VERSION" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')
        PLATFORM_MAJOR_MINOR=$(echo "$PLATFORM_VERSION" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')

        if [[ "$CURRENT_MAJOR_MINOR" == "$PLATFORM_MAJOR_MINOR" ]]; then
            echo "${GREEN}Major.Minor version matches ($CURRENT_MAJOR_MINOR). Skipping migration.${NC}"
        else
            echo "${YELLOW}Major.Minor version mismatch: current=$CURRENT_MAJOR_MINOR, target=$PLATFORM_MAJOR_MINOR.${NC}"

            if [[ "$MIGRATION_ENABLED" == true ]]; then
                echo "${YELLOW}Migration enabled: $CURRENT_VERSION -> $PLATFORM_VERSION.${NC}"
                if prompt_user_backup; then
                    run_migration_chart "$CURRENT_VERSION" "$PLATFORM_VERSION"
                else
                    echo "${YELLOW}Migration skipped by user. Continuing deployment without migration.${NC}"
                fi
            else
                echo "${YELLOW}╔════════════════════════════════════════════════════════════════╗${NC}"
                echo "${YELLOW}║                    ⚠️  WARNING                                 ║${NC}"
                echo "${YELLOW}║ Version mismatch detected but migration is DISABLED           ║${NC}"
                echo "${YELLOW}║ Current: $CURRENT_VERSION → Target: $PLATFORM_VERSION                                   ║${NC}"
                echo "${YELLOW}║                                                                ║${NC}"
                echo "${YELLOW}║ Migration can be enabled by removing the --no-migration flag  ║${NC}"
                echo "${YELLOW}║ Proceeding without migration may cause compatibility issues   ║${NC}"
                echo "${YELLOW}╚════════════════════════════════════════════════════════════════╝${NC}"
            fi
        fi

    elif [[ -d "$FAST_DATA_DIR" && -n "$(ls -A "$FAST_DATA_DIR")" ]]; then
        echo "${YELLOW}No version file and directory is not empty!${NC}"

        if [[ "$MIGRATION_ENABLED" == true ]]; then
            echo "Options:"
            echo "  1. Let migration-chart autodetect version using $FAST_DATA_DIR/extensions/kaapana-platform-chart-<version>.tgz"
            echo "  2. Exit to manually create $VERSION_FILE with correct version and rerun the deploy script."
            echo "  Generate the file with:"
            echo "    echo \"<0.5.3>\" > $VERSION_FILE"
            read -p "Choose option (1/2): " choice
            if [[ "$choice" == "1" ]]; then
                if prompt_user_backup; then
                    run_migration_chart "autodetect" "$PLATFORM_VERSION"
                else
                    echo "${YELLOW}Migration skipped by user. Continuing deployment without migration.${NC}"
                fi
            else
                echo "${RED}Please create the version file manually and rerun.${NC}"
                exit 1
            fi
        else
            echo "${YELLOW}╔════════════════════════════════════════════════════════════════╗${NC}"
            echo "${YELLOW}║                    ⚠️  WARNING                                 ║${NC}"
            echo "${YELLOW}║ Version file missing but directory is not empty               ║${NC}"
            echo "${YELLOW}║                                                                ║${NC}"
            echo "${YELLOW}║ Migration can be enabled with the --migration flag            ║${NC}"
            echo "${YELLOW}║ Continuing without migration - version file will be created   ║${NC}"
            echo "${YELLOW}╚════════════════════════════════════════════════════════════════╝${NC}"
        fi
    else
        echo "Unexpected state. Please check $FAST_DATA_DIR."
        exit 1
    fi
}

function setup_storage_classes() {
    require_microk8s_kubeconfig || return 1

    WORKDIR=$(mktemp -d)
    tar -xzf "$CHART_PATH" -C "$WORKDIR"
    KAAPANA_STORAGE_CHARTPATH="$WORKDIR/$PLATFORM_NAME/charts/kaapana-storage-chart"

    $HELM_EXECUTABLE -n kaapana-system upgrade --install kaapana-storageclass $KAAPANA_STORAGE_CHARTPATH \
        --create-namespace \
        --set-string global.main_node_name="$MAIN_NODE_NAME" \
        --set-string global.replica_count="$REPLICA_COUNT" \
        --set-string global.fast_data_dir="$FAST_DATA_DIR" \
        --set-string global.slow_data_dir="$SLOW_DATA_DIR"
}

function create_namespaces {
  local namespaces="$EXTENSIONS_NAMESPACE $SERVICES_NAMESPACE $ADMIN_NAMESPACE $HELM_NAMESPACE"

  if [ "$RESTRICTED_RBAC" = "true" ]; then
    # No permission to create namespaces: all must exist, incl. the initial project namespaces kaapana would create later
    for namespace in $namespaces $INITIAL_PROJECT_NAMESPACES; do
      if ! $KUBE get namespace "$namespace" >/dev/null 2>&1; then
        echo -e "${RED}Namespace '$namespace' does not exist or is not accessible (RESTRICTED_RBAC=true, namespaces are not created).${NC}"
        echo -e "${RED}Create it beforehand - e.g. in a managed Kubernetes cluster via the platform UI.${NC}"
        exit 1
      fi
      echo -e "${GREEN}Namespace '$namespace' exists and is accessible${NC}"
    done
  else
    for namespace in $namespaces; do
      $KUBE create namespace "$namespace" --dry-run=client -o yaml | $KUBE apply -f -
      echo -e "${GREEN}Namespace '$namespace' ensured${NC}"
    done
  fi
}

function deploy_chart {
    set_initial_project_namespaces
    if [ -z "$CONTAINER_REGISTRY_URL" ]; then
        echo "${RED}CONTAINER_REGISTRY_URL needs to be set! -> please adjust the kaapanactl.sh script!${NC}"
        echo "${RED}ABORT${NC}"
        exit 1
    fi

    if [ "${OFFLINE_MODE,,}" == true ] && [ -z "$CHART_PATH" ]; then
        echo "${RED}ERROR: CHART_PATH needs to be set when in OFFLINE_MODE!${NC}"
        exit 1
    fi

    # Helm keeps spaces and empty entries in a list, and the API server rejects them as CIDRs.
    # A single invalid entry would fail the whole installation, so the input is checked first.
    # Only IPv4 is accepted because the cluster network of the platform uses IPv4.
    local octet='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
    local cidr_re="^$octet\.$octet\.$octet\.$octet/([0-9]|[12][0-9]|3[0-2])\$"
    local ldap_cidrs=()
    for cidr in ${KEYCLOAK_LDAP_EGRESS_CIDRS//,/ }; do
        if [[ ! "$cidr" =~ $cidr_re ]]; then
            echo "${RED}ERROR: KEYCLOAK_LDAP_EGRESS_CIDRS entry '$cidr' is not an IPv4 CIDR (e.g. 10.20.30.40/32)!${NC}"
            exit 1
        fi
        ldap_cidrs+=("$cidr")
    done
    KEYCLOAK_LDAP_EGRESS_CIDRS=$(IFS=,; echo "${ldap_cidrs[*]}")

    get_domain

    if [ -z "$INSTANCE_NAME" ]; then
        INSTANCE_NAME=$DOMAIN
        echo "${YELLOW}No INSTANCE_NAME is set, setting it to $DOMAIN!${NC}"
    fi

    # Checked here as well as in the chart: helm --set-string drops backslashes and splits on
    # commas before the chart sees the value, so those would deploy silently altered.
    case "$PACS_PATIENT_ISSUER_POLICY" in
        fixed_issuer|supplement_issuer)
            local issuer_pattern='^[A-Za-z0-9._-]([A-Za-z0-9 ._-]{0,62}[A-Za-z0-9._-])?$'
            if ! [[ "$PACS_PATIENT_ISSUER_VALUE" =~ $issuer_pattern ]]; then
                echo "${RED}PACS_PATIENT_ISSUER_VALUE='$PACS_PATIENT_ISSUER_VALUE' is not valid for PACS_PATIENT_ISSUER_POLICY=$PACS_PATIENT_ISSUER_POLICY: use 1-64 letters, digits, space, dot, underscore or hyphen, not starting or ending with a space.${NC}"
                exit 1
            fi;;
    esac

    if [ "${GPU_SUPPORT,,}" == true ];then
        echo -e "${GREEN} -> GPU found ...${NC}"
    elif [ "$IS_MICROK8S" = true ]; then
        if [ ! "$QUIET" = "true" ];then
            while true; do
                read -e -p "No Nvidia GPU detected - Enable GPU support anyway?" -i " no" yn
                case $yn in
                    [Yy]* ) echo -e "${GREEN}ENABLING GPU SUPPORT${NC}" && GPU_SUPPORT=true; break;;
                    [Nn]* ) echo -e "${YELLOW}SET NO GPU SUPPORT${NC}" && GPU_SUPPORT=false; break;;
                    * ) echo "Please answer yes or no.";;
                esac
            done
        else
            echo -e "${YELLOW}QUIET-MODE active!${NC}"
        fi
    fi

    echo -e "${YELLOW}GPU_SUPPORT: $GPU_SUPPORT ${NC}"
    if [ "${GPU_SUPPORT,,}" == true ] && [ "$IS_MICROK8S" != true ]; then
        echo -e "-> GPU support: the NVIDIA GPU operator has to be provided by the cluster"
    elif [ "${GPU_SUPPORT,,}" == true ];then
        echo -e "-> enabling GPU in Microk8s ..."
        # gpu-operator is installed into its own namespace (gpu-operator-resources),
        # so it never appears in $deployments (helm ls -n $HELM_NAMESPACE) - check it directly
        if [[ $deployments == *"gpu-operator"* ]] || $HELM_EXECUTABLE status gpu-operator -n gpu-operator-resources >/dev/null 2>&1;then
            echo -e "-> gpu-operator chart already exists"
        else
            if [ "${OFFLINE_MODE,,}" == true ];then
                SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
                install_gpu_operator "$SCRIPT_DIR"
                if [ $? -eq 0 ]; then
                    echo "Offline GPU enabled!"
                else
                    echo "Offline GPU deployment failed!"
                    exit 1
                fi
            else

                # microk8s >= 1.36 no longer sets nvidia as the default containerd runtime
                # we therefore set nvidia as default (so that not every deployment needs to set the runtimeClassName individually)
                # (the offline path does the same via CONTAINERD_SET_AS_DEFAULT=1).
                microk8s enable nvidia --gpu-operator-driver host --gpu-operator-version $GPU_OPERATOR_VERSION \
                    --gpu-operator-set-as-default-runtime \
                    --gpu-operator-set cdi.enabled=false \
                    --gpu-operator-set toolkit.env[3].name=RUNTIME_CONFIG_SOURCE --gpu-operator-set \
                    toolkit.env[3].value='file=/var/snap/microk8s/current/args/containerd.toml'
            fi
        fi
    fi

    if [ "${DEV_MODE,,}" == true ]; then
        KAAPANA_INIT_PASSWORD="kaapana"
    else
        KAAPANA_INIT_PASSWORD="Kaapana2020!"
    fi

    if [ "${OFFLINE_MODE,,}" == true ] || [ "${DEV_MODE,,}" == false ]; then
        PULL_POLICY_IMAGES="IfNotPresent"
    else
        PULL_POLICY_IMAGES="Always"
    fi

    # configmap kube-public/local-registry-hosting is used by EDK if installed inside Kaapana, therefore should not already exist

    if [ "$IS_MICROK8S" = true ]; then
        echo "${YELLOW}Removing configmap kube-public/local-registry-hosting if exists...${NC}"
        $KUBE delete configmap -n kube-public local-registry-hosting --ignore-not-found=true
    fi

    if [ ! -z "$CHART_PATH" ]; then # Note: OFFLINE_MODE requires CHART_PATH
        echo -e "${YELLOW}We assume that that all images are already presented inside the microk8s.${NC}"
        echo -e "${YELLOW}Images are uploaded either with a previous deployment from a docker registry or uploaded from a tar or directly uploaded during building the platform.${NC}"

        if [ $(basename "$CHART_PATH") != "$PLATFORM_NAME-$PLATFORM_VERSION.tgz" ]; then
            echo "${RED} Version of chart_path $CHART_PATH differs from PROJECT_NAME: $PLATFORM_NAME and PLATFORM_VERSION: $PLATFORM_VERSION in the deployment script.${NC}"
            exit 1
        fi

        if [ ! "$QUIET" = "true" ];then
            while true; do
            echo -e "${YELLOW}You are deploying the platform in offline mode!${NC}"
                read -p "${YELLOW}Please confirm that you are sure that all images are present in microk8s (yes/no): ${NC}" yn
                    case $yn in
                        [Yy]* ) echo "${GREEN}Confirmed${NC}"; break;;
                        [Nn]* ) echo "${RED}Cancel${NC}"; exit;;
                        * ) echo "Please answer yes or no.";;
                    esac
            done
        else
            echo -e "${GREEN}QUIET: true -> SKIP USER INPUT ${NC}";
        fi

        echo -e "${YELLOW}Checking available images with version: $PLATFORM_VERSION ${NC}"
        set +e
        PRESENT_IMAGE_COUNT=$( microk8s.ctr images ls | grep $PLATFORM_VERSION | wc -l)
        set -e
        echo -e "${YELLOW}PRESENT_IMAGE_COUNT: $PRESENT_IMAGE_COUNT ${NC}"
        if [ "$PRESENT_IMAGE_COUNT" -lt "$VERSION_IMAGE_COUNT" ];then
            echo -e "${RED}There are only $PRESENT_IMAGE_COUNT present with the version $PLATFORM_VERSION - there seems to be an issue. ${NC}"
            exit 1
        else
            echo -e "${GREEN}PRESENT_IMAGE_COUNT: OK ${NC}"
        fi

        PREFETCH_EXTENSIONS=false
        CONTAINER_REGISTRY_USERNAME=""
        CONTAINER_REGISTRY_PASSWORD=""
    else
        echo "${YELLOW}Helm login registry...${NC}"
        check_credentials
        echo "${GREEN}Pulling platform chart from registry...${NC}"
        SCRIPT_PATH=$(dirname "$(realpath $0)")
        pull_chart "$PLATFORM_NAME" "$PLATFORM_VERSION" "$SCRIPT_PATH"
        CHART_PATH="$SCRIPT_PATH/$PLATFORM_NAME-$PLATFORM_VERSION.tgz"
    fi

    if [ "$IS_MICROK8S" = true ]; then
        # Kubernetes API endpoint
        INTERNAL_CIDR=$($KUBE get endpoints kubernetes -n default -o jsonpath="{.subsets[0].addresses[0].ip}/32")
        # Server IP
        if [[ "$DOMAIN" =~ ^(([1-9]?[0-9]|1[0-9][0-9]|2([0-4][0-9]|5[0-5]))\.){3}([1-9]?[0-9]|1[0-9][0-9]|2([0-4][0-9]|5[0-5]))$ ]]; then
            # external ip can differ from local ip, must be reachable due to keycloak (only in ip deployments)
            INTERNAL_CIDR="$DOMAIN/32,$INTERNAL_CIDR"
        fi
        SERVER_IP=$(hostname -I | awk -F ' ' '{print $1}')
        INTERNAL_CIDR="$SERVER_IP/32,$INTERNAL_CIDR"
    elif [[ -n "$API_SERVER_CIDR" ]]; then
        INTERNAL_CIDR="$API_SERVER_CIDR"
    else
        INTERNAL_CIDR=""
    fi
    INTERNAL_CIDR="10.152.183.0/24,10.1.0.0/16,$INTERNAL_CIDR"

    # kaapana-storage-chart only provides the hostpath and longhorn classes
    if [[ "$STORAGE_PROVIDER" == "microk8s.io/hostpath" || "$STORAGE_PROVIDER" == "driver.longhorn.io" ]]; then
        echo " Installing kaapana strorage class ..."
        setup_storage_classes
    else
        echo "${YELLOW}Storage provider '$STORAGE_PROVIDER': using existing storage class '$DEFAULT_SC', skipping kaapana storage classes.${NC}"
    fi

    echo "${GREEN}Checking for version difference and migration options...${NC}"
    # set to true by run_migration_chart when a migration actually runs
    # consumed by the keycloak chart to bootstrap the kaapana-admin client on upgrades
    KEYCLOAK_MIGRATION_BOOTSTRAP=false
    migrate

    # --- Keycloak admin password -----------------------------------------------
    # Every deploy sets the master-realm admin password and hands it to the
    # bootstrap job, which applies it to the admin user. Without a flag a fresh
    # random password is generated; with --set-keycloak-admin-password the
    # operator is prompted for one (an empty entry falls back to random). The
    # password is always printed after the deploy and is never validated against
    # a policy - an entered value is accepted as-is.
    KEYCLOAK_ADMIN_PASSWORD_TEMPORARY=false
    if [ "${SET_KEYCLOAK_ADMIN_PASSWORD:-false}" = true ]; then
        if [ ! -t 0 ] || [ "${QUIET:-false}" = true ]; then
            echo -e "${RED}--set-keycloak-admin-password needs an interactive terminal (not --quiet).${NC}"
            exit 1
        fi
        read -rsp "$(echo -e "${YELLOW}Keycloak admin password (empty = generate random): ${NC}")" KEYCLOAK_ADMIN_PASSWORD
        echo
        if [ -z "$KEYCLOAK_ADMIN_PASSWORD" ]; then
            KEYCLOAK_ADMIN_PASSWORD=$(_generate_keycloak_password)
            KEYCLOAK_ADMIN_PASSWORD_TEMPORARY=true
            echo -e "${GREEN}No password entered - generated a random one (shown after deploy).${NC}"
        fi
    else
        KEYCLOAK_ADMIN_PASSWORD=$(_generate_keycloak_password)
        KEYCLOAK_ADMIN_PASSWORD_TEMPORARY=true
        echo -e "${GREEN}Generated a random Keycloak admin password (shown after deploy).${NC}"
    fi
    # ---------------------------------------------------------------------------

    echo "${GREEN}Deploying $PLATFORM_NAME:$PLATFORM_VERSION as release $HELM_RELEASE_NAME${NC}"
    echo "${GREEN}CHART_PATH $CHART_PATH${NC}"

    local -a kube_helm_timeout_args=()
    if [[ -n "$KUBE_HELM_INSTALL_TIMEOUT" ]]; then
        kube_helm_timeout_args+=(
            --set
            "kube-helm-chart.timeouts.helmInstallTimeout=$KUBE_HELM_INSTALL_TIMEOUT"
        )
    fi
    if [[ -n "$KUBE_HELM_DELETION_TIMEOUT" ]]; then
        kube_helm_timeout_args+=(
            --set
            "kube-helm-chart.timeouts.helmDeletionTimeout=$KUBE_HELM_DELETION_TIMEOUT"
        )
    fi
    if [[ ${#kube_helm_timeout_args[@]} -gt 0 ]]; then
        echo "${YELLOW}Applying kube-helm timeout overrides.${NC}"
    fi

    create_namespaces

    # Build helm command with optional --plain-http flag
    HELM_INSTALL_CMD="$HELM_EXECUTABLE -n $HELM_NAMESPACE install"
    if [ "$PLAIN_HTTP" = true ]; then
        HELM_INSTALL_CMD="$HELM_INSTALL_CMD --plain-http"
    fi
    # CRDs are cluster-scoped; with RESTRICTED_RBAC they have to be installed by the cluster administrators
    if [ "$RESTRICTED_RBAC" = "true" ]; then
        HELM_INSTALL_CMD="$HELM_INSTALL_CMD --skip-crds"
    else
        # Helm does not update existing CRDs
        $HELM_EXECUTABLE show crds "$CHART_PATH" | $KUBECTL_EXECUTABLE apply --server-side --force-conflicts -f -
    fi

    DEFAULT_PROXY="http://squid-proxy-service.${ADMIN_NAMESPACE}.svc.cluster.local:3128"
    # The proxy of this host doesn't necessarily apply to a remote cluster
    if [ "$IS_MICROK8S" != true ]; then
        echo -e "${CYAN} -> Not a local microk8s cluster ...${NC}"

        if [ ! "$QUIET" = "true" ]; then
            while true; do
                read -e -p "Do you want to set a proxy for this deployment?" -i " no" yn
                case $yn in
                    [Yy]* )
                        EXISTING_PROXY=$(grep "http_proxy=" /etc/environment | cut -d'=' -f2 | sed 's/"//g' || echo "")
                        read -e -p "Enter proxy URL: " -i "$EXISTING_PROXY" user_proxy
                        http_proxy="$user_proxy"
                        https_proxy="$user_proxy"

                        echo -e "${GREEN} -> Proxies set for this session.${NC}"
                        break
                        ;;
                    [Nn]* )
                        echo -e "${YELLOW}SET NO PROXIES${NC}"
                        http_proxy=""
                        https_proxy=""
                        break
                        ;;
                    * ) echo "Please answer yes or no.";;
                esac
            done
        else
            echo -e "${YELLOW}QUIET-MODE active! Defaulting to no proxy.${NC}"
            http_proxy=""
            https_proxy=""
        fi
    fi
    echo "proxy settings: http_proxy=$http_proxy, https_proxy=$https_proxy"

    ALL_MANAGED_NAMESPACES="$EXTENSIONS_NAMESPACE,$SERVICES_NAMESPACE,$ADMIN_NAMESPACE,${INITIAL_PROJECT_NAMESPACES// /,}${EXTRA_MANAGED_NAMESPACES:+,$EXTRA_MANAGED_NAMESPACES}"

    $HELM_INSTALL_CMD $CHART_PATH \
    --set-string global.credentials_registry_username="$CONTAINER_REGISTRY_USERNAME" \
    --set-string global.credentials_registry_password="$CONTAINER_REGISTRY_PASSWORD" \
    --set-string global.credentials_minio_username="$CREDENTIALS_MINIO_USERNAME" \
    --set-string global.credentials_minio_password="$CREDENTIALS_MINIO_PASSWORD" \
    --set-string global.credentials_grafana_username="$GRAFANA_USERNAME" \
    --set-string global.credentials_grafana_password="$GRAFANA_PASSWORD" \
    --set-string global.credentials_keycloak_admin_username="$KEYCLOAK_ADMIN_USERNAME" \
    --set-string global.credentials_keycloak_admin_password="$KEYCLOAK_ADMIN_PASSWORD" \
    --set global.keycloak_admin_password_temporary="${KEYCLOAK_ADMIN_PASSWORD_TEMPORARY:-false}" \
    --set global.keycloak_migration_bootstrap="${KEYCLOAK_MIGRATION_BOOTSTRAP:-false}" \
    --set-string global.dicom_port="$DICOM_PORT" \
    --set-string global.fast_data_dir="$FAST_DATA_DIR" \
    --set-string global.services_namespace=$SERVICES_NAMESPACE \
    --set-string global.extensions_namespace=$EXTENSIONS_NAMESPACE \
    --set-string global.admin_namespace=$ADMIN_NAMESPACE \
    --set global.gpu_support=$GPU_SUPPORT \
    --set-string global.helm_namespace="$ADMIN_NAMESPACE" \
    --set-string global.helm_default_namespace="$HELM_NAMESPACE" \
    --set global.oidc_client_secret=$OIDC_CLIENT_SECRET \
    --set global.include_reverse_proxy=$INCLUDE_REVERSE_PROXY \
    --set-string global.hostname="$DOMAIN" \
    --set-string global.http_port="$HTTP_PORT" \
    --set-string global.https_port="$HTTPS_PORT" \
    --set global.internalCidrs="{$INTERNAL_CIDR}" \
    --set-string squid-proxy.upstreamHttpProxy="$http_proxy" \
    --set-string squid-proxy.upstreamHttpsProxy="$https_proxy" \
    --set-string squid-proxy.upstreamNoProxy="${EXTERNAL_INGRESS:+$DOMAIN}" \
    --set-string global.http_proxy="$DEFAULT_PROXY" \
    --set-string global.https_proxy="$DEFAULT_PROXY" \
    --set global.offline_mode=$OFFLINE_MODE \
    --set global.prefetch_extensions=$PREFETCH_EXTENSIONS \
    --set-string global.pull_policy_images="$PULL_POLICY_IMAGES" \
    --set-string global.pull_policy_jobs="$PULL_POLICY_IMAGES" \
    --set-string global.pull_policy_pods="$PULL_POLICY_IMAGES" \
    --set-string global.registry_url="$CONTAINER_REGISTRY_URL" \
    --set global.plain_http=$PLAIN_HTTP \
    --set-string global.helm_release_name="$HELM_RELEASE_NAME" \
    --set-string global.helm_chart_name="$PLATFORM_NAME" \
    --set-string global.platform_prefix="$PLATFORM_PREFIX" \
    --set-string global.public_project_id="$PUBLIC_PROJECT_ID" \
    --set-string global.deployment_timestamp="$DEPLOYMENT_TIMESTAMP" \
    --set-string global.mount_points_to_monitor="$MOUNT_POINTS_TO_MONITOR" \
    --set-string global.slow_data_dir="$SLOW_DATA_DIR" \
    --set-string global.instance_uid="$INSTANCE_UID" \
    --set-string global.instance_name="$INSTANCE_NAME" \
    --set-string global.login_header="$LOGIN_HEADER" \
    --set-string global.login_subheader="$LOGIN_SUBHEADER" \
    --set-string global.login_notice="$LOGIN_NOTICE" \
    --set-string global.login_institution_name="$LOGIN_INSTITUTION_NAME" \
    --set-string global.login_institution_logo="$LOGIN_INSTITUTION_LOGO" \
    --set global.dev_mode=$DEV_MODE \
    --set-string global.kaapana_init_password="$KAAPANA_INIT_PASSWORD" \
    --set-string global.pacs_memory_limit="$PACS_MEMORY_LIMIT" \
    --set-string global.pacs_patient_issuer_policy="$PACS_PATIENT_ISSUER_POLICY" \
    --set-string global.pacs_patient_issuer_value="$PACS_PATIENT_ISSUER_VALUE" \
    --set-string global.airflow_memory_limit="$AIRFLOW_MEMORY_LIMIT" \
    --set-string global.opensearch_memory_limit="$OPENSEARCH_MEMORY_LIMIT" \
    --set-string global.pacs_memory_request="$PACS_MEMORY_REQUEST" \
    --set-string global.airflow_memory_request="$AIRFLOW_MEMORY_REQUEST" \
    --set-string global.opensearch_memory_request="$OPENSEARCH_MEMORY_REQUEST" \
    --set-string global.airflow_parallelism="$AIRFLOW_PARALLELISM" \
    --set-string global.airflow_cpu_limit="$AIRFLOW_CPU_LIMIT" \
    --set-string global.airflow_cpu_request="$AIRFLOW_CPU_REQUEST" \
    --set-string global.smtp_host="$SMTP_HOST" \
    --set-string global.smtp_port="$SMTP_PORT" \
    --set-string global.smtp_username="$SMTP_USERNAME" \
    --set-string global.smtp_password="$SMTP_PASSWORD" \
    --set-string global.email_address_sender="$EMAIL_ADDRESS_SENDER" \
    --set-string global.storage_class_fast="$STORAGE_CLASS_FAST" \
    --set-string global.storage_class_slow="$STORAGE_CLASS_SLOW" \
    --set-string global.storage_class_workflow="$STORAGE_CLASS_WORKFLOW" \
    --set global.no_read_write_many_support="$NO_READ_WRITE_MANY_SUPPORT" \
    --set-string global.main_node_name="$MAIN_NODE_NAME" \
    --set-string global.volume_slow_data="$VOLUME_SLOW_DATA" \
    --set-string global.storage_node="$STORAGE_NODE" \
    ${KEYCLOAK_LDAP_EGRESS_CIDRS:+--set global.keycloak_ldap_egress_cidrs="{$KEYCLOAK_LDAP_EGRESS_CIDRS}"} \
    "${kube_helm_timeout_args[@]}" \
    --set global.restricted_rbac="$RESTRICTED_RBAC" \
    --set global.is_microk8s="$IS_MICROK8S" \
    --set global.all_managed_namespaces="{${ALL_MANAGED_NAMESPACES}}" \
    --set-string global.external_ingress="$EXTERNAL_INGRESS" \
    --set-string global.external_ingress_namespace="$EXTERNAL_INGRESS_NAMESPACE" \
    --set-json global.external_ingress_annotations="$EXTERNAL_INGRESS_ANNOTATIONS" \
    --name-template "$HELM_RELEASE_NAME"

    echo -e ""
    echo -e "${YELLOW}══════════════════════════════════════════════════${NC}"
    echo -e "${YELLOW}  Keycloak admin password:${NC}"
    echo -e "${GREEN}    $KEYCLOAK_ADMIN_PASSWORD${NC}"
    if [ "$KEYCLOAK_ADMIN_PASSWORD_TEMPORARY" = true ]; then
        echo -e "${YELLOW}  Temporary - change it on first login in the Keycloak UI.${NC}"
    fi
    echo -e "${YELLOW}══════════════════════════════════════════════════${NC}"
    echo -e ""

    # In case of timeout-issues in kube helm increase the default timeouts by setting


    # pull_policy_jobs and pull_policy_pods only there for backward compatibility as of version 0.2.0
    if [ ! -z "$CONTAINER_REGISTRY_USERNAME" ] && [ ! -z "$CONTAINER_REGISTRY_PASSWORD" ]; then
        rm $CHART_PATH
    fi

    print_deployment_done
    update_coredns_rewrite
    CONTAINER_REGISTRY_USERNAME=""
    CONTAINER_REGISTRY_PASSWORD=""
}

function pull_chart {
    local chart_name=$1
    local chart_version=$2
    local dest_dir=$3

    MAX_RETRIES=30
    i=1
    while [ $i -le $MAX_RETRIES ];
    do
        echo -e "${YELLOW}Pulling chart: ${CONTAINER_REGISTRY_URL}/${chart_name} with version ${chart_version} ${NC}"
        HELM_PULL_CMD="$HELM_EXECUTABLE pull"
        [ "$PLAIN_HTTP" = true ] && HELM_PULL_CMD="$HELM_PULL_CMD --plain-http"
        $HELM_PULL_CMD oci://${CONTAINER_REGISTRY_URL}/${chart_name} \
            --version ${chart_version} -d ${dest_dir} \
            && break \
            || ( echo -e "${RED}Failed -> retry${NC}" && sleep 1 )
        ((i++))
    done

    if [ ! -f "${dest_dir}/${chart_name}-${chart_version}.tgz" ]; then
        echo -e "${RED}Could not pull chart! -> abort${NC}"
        echo -e "${YELLOW}This can be related to issues on the registry side or connection issues.${NC}"
        echo -e "${YELLOW}Retrying the deployment script might solve this issue.${NC}"
        exit 1
    fi
}

function check_credentials {
    while true; do
        if [ -z "$CONTAINER_REGISTRY_USERNAME" ] || [ -z "$CONTAINER_REGISTRY_PASSWORD" ]; then
            echo -e "${YELLOW}Please enter the credentials for the Container-Registry!${NC}"
                read -p '**** username: ' CONTAINER_REGISTRY_USERNAME
                read -s -p '**** password: ' CONTAINER_REGISTRY_PASSWORD
        else
            echo -e "${GREEN}Credentials found!${NC}"
            break
        fi
    done
    STRIPPED_CONTAINER_REGISTRY_URL=$(echo "$CONTAINER_REGISTRY_URL" | sed -E 's~^https?://~~' | cut -d'/' -f1)

    # Build helm registry login command with optional --plain-http flag
    HELM_LOGIN_CMD="$HELM_EXECUTABLE registry login"
    if [ "$PLAIN_HTTP" = true ]; then
        HELM_LOGIN_CMD="$HELM_LOGIN_CMD --plain-http"
    fi

    $HELM_LOGIN_CMD -u $CONTAINER_REGISTRY_USERNAME -p $CONTAINER_REGISTRY_PASSWORD $(echo "$CONTAINER_REGISTRY_URL" | cut -d/ -f1)
}

function install_certs {
    if [ "$EUID" -ne 0 ]
    then echo -e "${RED}The installation of certs requires root privileges!";
        exit 1
    fi

    if [ ! -f ./tls.key ] || [ ! -f ./tls.crt ]; then
        echo -e "${RED}tls.key or tls.crt not found in this directory.${NC}"
        echo -e "${RED}Rename and copy the files first.${NC}"
        exit 1
    fi

    # trusted by OpenSearch, OpenSearch Dashboards and dicom-web-filter instead of tls.crt
    local ca_bundle_secret="ca-bundle"
    local ca_bundle_key="ca-bundle.pem"
    local ca_bundle_file
    ca_bundle_file=$(mktemp)
    cat ./tls.crt > "$ca_bundle_file"
    echo >> "$ca_bundle_file"
    for system_ca_bundle in /etc/ssl/certs/ca-certificates.crt /etc/ssl/cert.pem /etc/pki/tls/certs/ca-bundle.crt; do
        if [ -f "$system_ca_bundle" ]; then
            cat "$system_ca_bundle" >> "$ca_bundle_file"
            break
        fi
    done

    # update cert and CA bundle and restart the pods using them in a namespace
    update_namespace() {
        local ns=$1
        echo -e "\nUpdating certificate in namespace: ${ns}"

        $KUBE delete secret certificate -n "$ns" 2>/dev/null || true
        # ca.crt pins the certificate for an external ingress controller connecting to oauth2-proxy
        $KUBE create secret generic certificate --type=kubernetes.io/tls --namespace "$ns" \
            --from-file=tls.key=./tls.key --from-file=tls.crt=./tls.crt --from-file=ca.crt=./tls.crt

        # replace instead of apply: the last-applied annotation would exceed the 256 KiB annotation limit
        local ca_bundle_manifest
        ca_bundle_manifest=$($KUBE create secret generic "$ca_bundle_secret" --namespace "$ns" \
            --from-file="${ca_bundle_key}=${ca_bundle_file}" --dry-run=client -o yaml)
        if ! echo "$ca_bundle_manifest" | $KUBE replace -f - >/dev/null 2>&1; then
            echo "$ca_bundle_manifest" | $KUBE create -f - >/dev/null
        fi
        echo "secret/$ca_bundle_secret updated"

        # restart via the Deployment, so its update strategy applies
        local pods_json deployments="" other_pods rs
        pods_json=$($KUBE get pods -n "$ns" -o json | \
            jq --arg ca "$ca_bundle_secret" '[.items[] | select(any(.spec.volumes[]?; .secret?.secretName == "certificate" or .secret?.secretName == $ca))]')
        for rs in $(echo "$pods_json" | jq -r '.[].metadata.ownerReferences[]? | select(.kind == "ReplicaSet") | .name' | sort -u); do
            deployments="$deployments $($KUBE -n "$ns" get rs "$rs" -o jsonpath='{.metadata.ownerReferences[?(@.kind=="Deployment")].name}' 2>/dev/null)"
        done
        deployments=$(echo $deployments | tr ' ' '\n' | sort -u)
        other_pods=$(echo "$pods_json" | jq -r '.[] | select(all(.metadata.ownerReferences[]?; .kind != "ReplicaSet")) | .metadata.name')

        if [ -n "$deployments" ] || [ -n "$other_pods" ]; then
            echo -e "Restarting pods using the certificate or CA bundle:"
            for deployment in $deployments; do
                echo -e "  - deployment/$deployment"
                if ! $KUBE -n "$ns" rollout restart deployment "$deployment" >/dev/null; then
                    echo -e "${YELLOW} Warning: Failed to restart deployment $deployment${NC}"
                fi
            done
            for pod in $other_pods; do
                echo -e "  - pod/$pod"
                if ! $KUBE -n "$ns" delete pod "$pod" --grace-period=120 2>/dev/null; then
                    echo -e "${YELLOW} Warning: Failed to restart pod $pod${NC}"
                fi
            done
            # wait only after all restarts were triggered, so they run in parallel
            for deployment in $deployments; do
                if ! $KUBE -n "$ns" rollout status deployment "$deployment" --timeout=300s >/dev/null; then
                    echo -e "${YELLOW} Warning: deployment $deployment did not become ready${NC}"
                fi
            done
        else
            echo -e "No pods found mounting certificate secret"
        fi
    }

    update_namespace "$ADMIN_NAMESPACE"
    update_namespace "$SERVICES_NAMESPACE"
    rm -f "$ca_bundle_file"

    # copy certificates
    if [ -n "$FAST_DATA_DIR" ]; then
        mkdir -p "$FAST_DATA_DIR/tls"
        cp ./tls.key ./tls.crt "$FAST_DATA_DIR/tls/"
        chmod 600 "$FAST_DATA_DIR/tls/tls.key"
    fi

    echo -e "\n${GREEN}DONE${NC}"
}

function print_deployment_done {
    echo -e "${GREEN}Deployment done."
    print_resource_configs
    echo -e "Please wait till all components have been downloaded and started."
    echo -e "You can check the progress with:"
    echo -e "watch $KUBE get pods -A"
    echo -e "When all pod are in the \"running\" or \"completed\" state,${NC}"

    if [ -v DOMAIN ];then
        echo -e "${GREEN}you can visit: https://$DOMAIN:$HTTPS_PORT/"
        echo -e "You should be welcomed by the login page."
        echo -e "Initial credentials:"
        echo -e "username: kaapana"
        echo -e "password: ${KAAPANA_INIT_PASSWORD} ${NC}"
    fi
}

function print_resource_configs {
    echo "Total memory of the node: $(awk "BEGIN {printf \"%.2f\", $TOTAL_MEMORY/1024}") Gi"
    echo "Allocatable memory of the node: $(awk "BEGIN {printf \"%.2f\", $ALLOCATABLE_MEMORY/1024}") Gi"
    echo ""
    echo "PACS minimum memory request: $(awk "BEGIN {printf \"%.2f\", $PACS_MEMORY_REQUEST/1024}") Gi"
    echo "PACS maximum memory limit: $(awk "BEGIN {printf \"%.2f\", $PACS_MEMORY_LIMIT/1024}") Gi"
    echo ""
    echo "Airflow minimum memory request: $(awk "BEGIN {printf \"%.2f\", $AIRFLOW_MEMORY_REQUEST/1024}") Gi"
    echo "Airflow maximum memory limit: $(awk "BEGIN {printf \"%.2f\", $AIRFLOW_MEMORY_LIMIT/1024}") Gi"
    echo ""
    echo "Opensearch minimum memory request: $(awk "BEGIN {printf \"%.2f\", $OPENSEARCH_MEMORY_REQUEST/1024}") Gi"
    echo "Opensearch maximum memory limit: $(awk "BEGIN {printf \"%.2f\", $OPENSEARCH_MEMORY_LIMIT/1024}") Gi"
    echo ""
}

# Validate if a given kubeconfig file matches the current MicroK8s cluster.
function kubeconfig_matches_microk8s {
    local kubeconfig_path="$1"
    local USER_KUBE_CONFIG
    local MICROK8S_KUBE_CONFIG
    local USER_KUBE_SYSTEM_UID
    local MICROK8S_KUBE_SYSTEM_UID
    local KUBECONFIG_MATCHES=false

    USER_KUBE_CONFIG="$(microk8s.kubectl --kubeconfig "$kubeconfig_path" config view --raw 2>/dev/null)"
    MICROK8S_KUBE_CONFIG="$(microk8s.kubectl config view --raw 2>/dev/null)"
    if [ -n "$USER_KUBE_CONFIG" ] && [ "$USER_KUBE_CONFIG" = "$MICROK8S_KUBE_CONFIG" ]; then
        KUBECONFIG_MATCHES=true
    elif [ "$(sed -E "s#^([[:space:]]*server:[[:space:]]*https://)[^:]+(:[0-9]+)\$#\1<host>\2#" <<<"$USER_KUBE_CONFIG")" = "$(sed -E "s#^([[:space:]]*server:[[:space:]]*https://)[^:]+(:[0-9]+)\$#\1<host>\2#" <<<"$MICROK8S_KUBE_CONFIG")" ]; then
        USER_KUBE_SYSTEM_UID="$(microk8s.kubectl --kubeconfig "$kubeconfig_path" get namespace kube-system -o "jsonpath={.metadata.uid}" 2>/dev/null)"
        MICROK8S_KUBE_SYSTEM_UID="$(microk8s.kubectl get namespace kube-system -o "jsonpath={.metadata.uid}" 2>/dev/null)"
        if [ -n "$USER_KUBE_SYSTEM_UID" ] && [ "$USER_KUBE_SYSTEM_UID" = "$MICROK8S_KUBE_SYSTEM_UID" ]; then
            KUBECONFIG_MATCHES=true
        fi
    fi

    [ "$KUBECONFIG_MATCHES" = true ]
}

# Hard gate before any Helm call. Not in main() so that install/help still work
# without microk8s, and not only in preflight, which the user can click past.
# Helm and kubectl target the local microk8s, or the cluster of KUBE_CONTEXT if it is set.
function select_target_cluster {
    if [ -z "$KUBE_CONTEXT" ]; then
        return
    fi
    IS_MICROK8S=false
    HELM_EXECUTABLE="$HELM_BINARY --kube-context=$KUBE_CONTEXT"
    KUBECTL_EXECUTABLE="kubectl --context=$KUBE_CONTEXT"
    KUBE="$KUBECTL_EXECUTABLE"
}

function require_microk8s_kubeconfig {
    # Explicitly chosen cluster: no microk8s kubeconfig involved
    if [ -n "$KUBE_CONTEXT" ]; then
        return 0
    fi

    # $HELM_EXECUTABLE carries the --kubeconfig flag and is expanded unquoted,
    # so spaces or globs in the path would split it.
    case "$MICROK8S_KUBECONFIG" in
        *[[:space:]]*|*'*'*|*'?'*|*'['*)
            echo -e "${RED}\$MICROK8S_KUBECONFIG must not contain whitespace or glob characters.${NC}"
            echo -e "${RED}Got: $MICROK8S_KUBECONFIG${NC}"
            return 1
            ;;
    esac

    # Check that the kubeconfig file exists and is readable.
    if [ ! -f "$MICROK8S_KUBECONFIG" ]; then
        echo -e "${RED}MicroK8s kubeconfig not found: $MICROK8S_KUBECONFIG${NC}"
        echo -e "${RED}Is MicroK8s installed? Set \$MICROK8S_KUBECONFIG if it lives elsewhere.${NC}"
        return 1
    fi

    # Check that the kubeconfig file is readable by the current user.
    if [ ! -r "$MICROK8S_KUBECONFIG" ]; then
        echo -e "${RED}MicroK8s kubeconfig is not readable: $MICROK8S_KUBECONFIG${NC}"
        echo -e "${RED}Add your user to the 'microk8s' group and start a new session, then retry.${NC}"
        return 1
    fi
}

function preflight_checks {
    echo -e "${GREEN}#################################  RUNNING PREFLIGHT CHECKS  #########################################${NC}"

    # Holds the state of the setup after preflight checks:
    # 0 = OK
    # 100=POTENTIAL PROBLEMS - could lead to upstream problems
    # 200=MANIFESTED PROBLEMS - very probably lead to problems
    # 300=CATASTROPHIC PROBLEMS - definitely leads to problems, continuation not possible

    # Since bash has no support for multidimensional arrays every test needs to add exactly one element to this arrays
    SEVERITY=()
    TEST_FAILDS=()
    TEST_NAMES=()
    RESULT_MSGS=()

    # ------ Tests
    SEVERITY+=(200)
    TEST_NAMES+=("Check if user is non-root")
    if [ "$EUID" -eq 0 ]; then
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Please run the script without root privileges!")
    else
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("(user: $USER)")
    fi

    SEVERITY+=(200)
    TEST_NAMES+=("Check if enough disk-space")
    SIZE="$(df -k --output=size /var/snap | tail -n1)"
    if [ "$SIZE" -lt 81920000 ]; then
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Your disk space is too small to deploy the system.\nThere should be at least 80 GiBytes available @ /var/snap")
    else
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("(size: $SIZE)")
    fi

    SEVERITY+=(300)
    TEST_NAMES+=("Check that helm is available")
    if ! [ -x "$(command -v helm)" ]; then
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Install server dependencies first!")
    else
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    fi

    SEVERITY+=(300)
    TEST_NAMES+=("Check that kubectl is installed")
    if ! [ -x $(command -v $KUBE >/dev/null 2>&1) ]; then
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Install server dependencies first!")
    else
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    fi

    SEVERITY+=(300)
    TEST_NAMES+=("Check that the microk8s kubeconfig is readable")
    if [ -r "$MICROK8S_KUBECONFIG" ]; then
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    else
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Helm needs $MICROK8S_KUBECONFIG. Install microk8s and make sure you are in the 'microk8s' group.")
    fi

    # Advisory only: Helm in this script uses $MICROK8S_KUBECONFIG, not this file.
    # But a user executing manual helm commands may run into issues if this file does not match the current cluster.
    SEVERITY+=(50)
    TEST_NAMES+=("Check if ~/.kube/config matches this microk8s cluster")
    if kubeconfig_matches_microk8s "$HOME/.kube/config"; then
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    else
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Your kubeconfig does not address this microk8s cluster. kaapanactl passes $MICROK8S_KUBECONFIG to Helm, so this does not affect the deployment. However, if you run Helm commands manually, you may need to set KUBECONFIG=$MICROK8S_KUBECONFIG or merge the configs.")
    fi

    SEVERITY+=(100)
    GROUPNAME="microk8s"
    TEST_NAMES+=("Check if user is member of $GROUPNAME...")
    if id -nG "$USER" | grep -qw "$GROUPNAME"; then
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    else
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("")
    fi

    SEVERITY+=(300)
    TEST_NAMES+=("Check if kubectl is working")
    $KUBE get pods --all-namespaces &> /dev/null
    if [ $? -eq 0 ]; then
        TEST_FAILDS+=(false)
        RESULT_MSGS+=("")
    else
        TEST_FAILDS+=(true)
        RESULT_MSGS+=("Kubectl could not communicate with the server.\nHave a look at the output,\nCheck if the correct server certificate file is in place @ ~/.kube/config,\nCheck if the IP address in the certificate matches the IP address of the server\nand try again.")
    fi


    # Reporting Table
    printf "%-4s %-60s %-15s\n" "Sev" "Test" "Result"
    for i in ${!SEVERITY[@]}; do

        if [ "${TEST_FAILDS[$i]}" = true ]; then
            if [ "${SEVERITY[$i]}" -ge 200 ]; then
                STATUS="${RED}failed${NC}"
            else
                STATUS="${YELLOW}failed${NC}"
            fi
        else
            STATUS="${GREEN}ok${NC}"
        fi

        printf "%-4d %-60s %-15s\n" "${SEVERITY[$i]}" "${TEST_NAMES[$i]}" "$STATUS"

        if [ ! -z "${RESULT_MSGS[$i]}" ]; then
            if [ "${TEST_FAILDS[$i]}" = true ]; then
                if [ "${SEVERITY[$i]}" -ge 200 ]; then
                    echo -e "${RED}${RESULT_MSGS[$i]}${NC}"
                else
                     echo -e "${YELLOW}${RESULT_MSGS[$i]}${NC}"
                fi
            else
                echo -e "${GREEN}${RESULT_MSGS[$i]}${NC}"
            fi
        fi
    done

    # Act on Test Results
    MAX_SEVERITY=0
    for i in ${!SEVERITY[@]}; do
        # Maximum Severity of a failed test
        if [ "${TEST_FAILDS[$i]}" = true ]; then
            TEST_SEVERITY="${SEVERITY[$i]}"
            MAX_SEVERITY=$((MAX_SEVERITY>TEST_SEVERITY? MAX_SEVERITY : TEST_SEVERITY))
        fi
    done


    echo " "
    if [ "$MAX_SEVERITY" -gt 0 ]; then
        echo -e "${YELLOW}##################################  PREFLIGHT CHECK REPORT ##########################################${NC}"
    else
        echo -e "${GREEN}###################################  PREFLIGHT CHECK REPORT ###########################################${NC}"
    fi
    echo " "

    TERMINATE=false
    if [ "$MAX_SEVERITY" -ge 300 ]; then
        # 300-and growing
        echo -e "${RED}Problems with a very high severity have been found! ${NC}"
        echo -e "${RED}A continuation of this script is not possible.${NC}"
        echo -e "${RED}Please fix the failed tests first! ${NC}"
        #exit 1
        TERMINATE=true
    elif [ "$MAX_SEVERITY" -ge 200 ]; then
        # 200-299
        echo -e "${RED}Problems with a high severity have been found! ${NC}"
        echo -e "${RED}This will most probably lead to problems in the operation or even installation of the platform.${NC}"
        echo -e "${RED}Please consider fixing this problems before continuing, it is highly recommended.${NC}"
        TERMINATE=true
    elif [ "$MAX_SEVERITY" -ge 100 ]; then
        # 100-199
        echo -e "${YELLOW}Problems with a medium severity have been found! ${NC}"
        echo -e "${YELLOW}Since your system is out of the specified constraints for the platform, problems during operation or the installation can occur.${NC}"
        echo -e "${YELLOW}Please consider fixing this problems before continuing, it is highly recommended.${NC}"
        TERMINATE=true
    elif [ "$MAX_SEVERITY" -ge 1 ]; then
        # 1-99
        echo -e "${YELLOW}Problems with a low severity have been found! ${NC}"
        echo -e "${YELLOW}Please consider fixing this problems before continuing, it is highly recommended.${NC}"
    else
        echo -e "${GREEN}No major problems have been found! ${NC}"
    fi

    echo " "

    if [ "$TERMINATE" = "true" ]; then
        if [ "$QUIET" = "false" ] ; then
            while true; do
                read -e -p "Do you want to fix the problems before continuing? (Recommended)" -i " no" yn
                case $yn in
                    [Yy]* ) echo "${RED}exiting...${NC}" && exit 1; break;;
                    [Nn]* ) echo "${YELLOW}continuing (be aware that you leaving the supported path, its dangerous here watch your step!)${NC}"; break;;
                    * ) echo "Please answer yes or no.";;
                esac
            done
        else
            echo -e "${RED}Exiting since you run in quiet mode${NC}"
            exit 1
        fi
    fi

    echo -e "${GREEN}################################  PREFLIGHT CHECKS COMPLETED  #########################################${NC}"
}

function update_coredns_rewrite() {
    # Get the hostname from helm values
    local hostname=$DOMAIN # $(helm get values kaapana-platform-chart -o json | jq -r ".global.hostname")
    if [ -z "$hostname" ]; then
        echo "Error: hostname not"
        return 1
    fi

    # If hostname starts with a number it is considerd an IP and dns rewrite is skipped
    if [[ "$hostname" =~ ^[0-9] ]]; then
        echo "Skipped DNS rewrite because ${hostname} seems to be an IP Adress"
        return 0
    fi

    # With an external ingress the hostname has to resolve to it: oauth2-proxy then only serves HTTP inside the cluster
    if [ -n "$EXTERNAL_INGRESS" ]; then
        echo "Skipped DNS rewrite because EXTERNAL_INGRESS=$EXTERNAL_INGRESS"
        return 0
    fi

    # The CoreDNS ConfigMap lives in kube-system, which is not accessible without cluster-scoped rights
    if [ "$RESTRICTED_RBAC" = "true" ]; then
        echo "Skipped DNS rewrite because RESTRICTED_RBAC=true (no access to kube-system)"
        return 0
    fi

    # Build the new rewrite rule.
    # Ensure both hostname and target are FQDNs (with trailing dots).
    local new_rule="rewrite name exact ${hostname}. oauth2-proxy-service.$ADMIN_NAMESPACE.svc.cluster.local."

    echo "Updating CoreDNS rewrite rule for hostname ${hostname}"

    # Retrieve the current CoreDNS ConfigMap and update the Corefile:
    # - Split the Corefile into lines.
    # - If a rewrite rule for our hostname exists, update it.
    # - Otherwise, insert the new rule before the first line starting with "kubernetes"
    $KUBE get configmap coredns -n kube-system -o json | jq --arg new_rule "$new_rule" --arg ns "$ADMIN_NAMESPACE"  '
    .data.Corefile |= (
        # Remove any rewrite lines for oauth2-proxy-service.<namespace>.svc.cluster.local.
        gsub("(?m)^[[:space:]]*rewrite name exact [^\\n]+ oauth2-proxy-service\\." + $ns + "\\.svc\\.cluster\\.local\\.";"") |
        split("\n") as $lines |
        ($lines | to_entries) as $entries |
        ( $entries
          | map(select(.value | test("^[[:space:]]*kubernetes ")))
          | .[0].key // ($lines | length)
        ) as $kube_index |
        ($lines[0:$kube_index] + [$new_rule] + $lines[$kube_index:]) | join("\n")
    )
    | del(.metadata.annotations["kubectl.kubernetes.io/last-applied-configuration"])
    | del(.metadata.managedFields)
    ' > /tmp/coredns.json

    # Replace the ConfigMap entirely.
    $KUBE replace -f /tmp/coredns.json
    if [ $? -eq 0 ]; then
        echo "CoreDNS ConfigMap updated successfully."
    else
        echo "Failed to update CoreDNS ConfigMap."
        return 1
    fi

    # Restart the CoreDNS deployment to load the new configuration.
    $KUBE rollout restart deployment coredns -n kube-system
    if [ $? -eq 0 ]; then
        echo "CoreDNS deployment restarted successfully."
    else
        echo "Failed to restart CoreDNS deployment."
        return 1
    fi
}

function check_system() {
    release="$1"
    helm_ns="${2:-default}"

    # Extract all resources from the Helm manifest
    resources=$(
    $HELM_EXECUTABLE get manifest "$release" -n "$helm_ns" \
        | $KUBE apply --dry-run=client -f - -o json \
        | jq -r '.items[] | "\(.kind)/\(.metadata.namespace)/\(.metadata.name)"'
    )

    all_healthy=true

    for res in $resources; do
    kind=$(echo "$res" | cut -d'/' -f1)
    ns=$(echo "$res" | cut -d'/' -f2)
    name=$(echo "$res" | cut -d'/' -f3)

    case $kind in
        Deployment)
        if ! $KUBE rollout status "deployment/$name" -n "$ns"; then
            echo "❌ Deployment $name not healthy"
            all_healthy=false
        fi
        ;;
        StatefulSet)
        if ! $KUBE rollout status "statefulset/$name" -n "$ns"; then
            echo "❌ StatefulSet $name not healthy"
            all_healthy=false
        fi
        ;;
        Pod)
        phase=$($KUBE get pod "$name" -n "$ns" -o jsonpath='{.status.phase}')
        if [[ "$phase" != "Running" && "$phase" != "Succeeded" ]]; then
            echo "❌ Pod $name is $phase"
            all_healthy=false
        fi

        # check readiness condition
        ready_cond=$($KUBE get pod "$name" -n "$ns" \
            -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')
        if [[ "$ready_cond" != "True" ]]; then
            echo "❌ Pod $name is not Ready yet"
            all_healthy=false
        fi
        ;;
        Job)
        if ! job=$($KUBE get job "$name" -n "$ns" -o json 2>/dev/null); then
            echo "ℹ️ Job $name already completed and removed"
            continue
        fi
        succeeded=$($KUBE get job "$name" -n "$ns" -o jsonpath='{.status.succeeded}')
        if [[ "$succeeded" != "1" ]]; then
            echo "❌ Job $name not successful"
            all_healthy=false
        fi
        ;;
        *)
        ;;
    esac
    done

    if [ "$all_healthy" = true ]; then
        echo "✅ All resources healthy"
    else
        echo "❌ Some resources are unhealthy"
        exit 1
    fi

}

function create_report {
    # Dont abort report generation on error
    set +euf +o pipefail
    # Pipe output also to file
    exec > >(tee -ia "kaapana-report-$(date +'%Y-%m-%d').log")

    # https://stackoverflow.com/a/17366594
    trap_fn() {
    [[ $DEBUG && $BASH_COMMAND != "unset DEBUG" &&  $BASH_COMMAND != "--- "* ]] && \
        printf "[%s:%s] %s\n" "$BASH_SOURCE" "$LINENO" "$BASH_COMMAND"
    return 0 # do not block execution in extdebug mode
    }

    trap trap_fn DEBUG

    function --- {
        unset DEBUG
        echo ""
        echo ""
        echo "-----------------------------------------------"
        echo "$1"
        echo "-----------------------------------------------"
        DEBUG=1
    }
cat << "EOF"


                           .=#%@@@%#-
                          .@@@@@@@@@@
                     .::::*@@@@@@@@+      :+##*+=.
                 .+%@@@@@@#  -@@@-       *@@@@@@@@#:
                -@@@@@@@@@+   #@#       -@@@@@@@@@@@=.=#%*=
                #@@@@@@@@#. :#@@@#=---=#@@@@@@@@@@@#+#@@@@@@*
           .:::=@@@@@@@%- -%@@@@@@@@@@@+.   .-===-.   #@@@@@@%
         +@@@@@@-:+@@@=  +@@@@@@@@@@@@=                +@@@@@@=
       :@@@@@@@#   %@=   @@@@@@@@@@@@@=                 .#@@@#  =##=
       %@@@@@@@=  =@@%.  +@@@@@@@@@@@@@+.    .:---.       +@%  :@@@@%
       *@@@@@@= .#@@@@@=  -%@@@@@@@@##*#@@@@@@@@@@@@*.    .@#  :@@@@@*
 .*@@#. #@@@*. +@@@@@@@@%.  -%@@@=.      *@@@@@@@@@@@@-  .#@@+  %@@@@@
.@@@@@#  %@=  *@@@@@@@@@@*   .@@=         +@@@@@@@@@@@@ -@@@@@#..%@@@#
#@@@@@%  %@.  %@@@@@@@@@@*   -@@+          *@@@@@@@@@@@:@@@@@@@@  %@@.
%@@@@@= *@@%: +@@@@@@@@@@.  =@@@@*.         -%@@@@@@@%:=@@@@@@@@= .@-
=@@@@=.%@@@@@+ =@@@@@@@*. -%@@@@@@@=          :=+**+-  .@@@@@@@@- :@.
 .-:  %@@@@@@@+  :===-   +@@@@@@@@@@#             .::.  =@@@@@@#:*@@*
     .@@@@@@@@%   :-:   .@@@@@@@@@@@@-         -#@@@@@@#-.-++=.*@@@@@-
      %@@@@@@@+ =@@@@@*..@@@@@@@@@@@@:        +@@@@@@@@@@%-   +@@@@@@+
       *@@@@@*  @@@@@@@% =@@@@@@@@@@#        .@@@@@@@@@@@@@@%@@@@@@@@=
        .---    +@@@@@@@  :#@@@@@@@@#:----.   @@@@@@@@@@@@+:.:#@@@@@%
                 -#@@@*.     :---..%@@@@@@@%= :@@@@@@@@@@:     :#@%+
                                   @@@@@@@@@@%  =#@@@@@@:
                                  :@@@@@@@@@@@#   .-#@@*
                                   #@@@@@@@@@@@*     +@%
 | |/ /                                   +@@@@@@@@@@@%+--+@@@@*-
 | ' / __ _  __ _ _ __   __ _ _ __   __ _  -+*#*+=-::+@@@@@@@@@@#
 |  < / _` |/ _` | '_ \ / _` | '_ \ / _` |            :@@@@@@@@@@:
 | . \ (_| | (_| | |_) | (_| | | | | (_| |             +@@@@@@@@=
 |_|\_\__,_|\__,_| .__/ \__,_|_| |_|\__,_|              #@@@@@*.
                 | |
  _   _          |_|       _____                       _
 | \ | |         | |      |  __ \                     | |
 |  \| | ___   __| | ___  | |__) |___ _ __   ___  _ __| |_ ___ _ __
 | . ` |/ _ \ / _` |/ _ \ |  _  // _ \ '_ \ / _ \| '__| __/ _ \ '__|
 | |\  | (_) | (_| |  __/ | | \ \  __/ |_) | (_) | |  | ||  __/ |
 |_| \_|\___/ \__,_|\___| |_|  \_\___| .__/ \___/|_|   \__\___|_|
                                     | |
                                     |_|
EOF
echo "Version: 0.5.3-latest"
echo "Report created on $(date +'%Y-%m-%d')"

--- "Basics"
uptime
free

--- "Last 2H Log"
journalctl --since "2 hours ago"

--- "Pod Status"
$KUBE get pods -A

--- "External Internet Access"
ping -c3 -i 0.2 www.dkfz-heidelberg.de

--- "Check Registry"
openssl s_client -connect $CONTAINER_REGISTRY_URL:443

--- "Check Registry Credentials"
if [ "$PLAIN_HTTP" = true ]; then
    $HELM_EXECUTABLE registry login --plain-http -u $CONTAINER_REGISTRY_USERNAME -p $CONTAINER_REGISTRY_PASSWORD $CONTAINER_REGISTRY_URL
else
    $HELM_EXECUTABLE registry login -u $CONTAINER_REGISTRY_USERNAME -p $CONTAINER_REGISTRY_PASSWORD $CONTAINER_REGISTRY_URL
fi

--- "Systemd Status"
systemd status

--- "Kernel Modules"
lsmod

--- "Storage"
df -h

--- "Snaps"
snap list

--- "k8s Pods"
$KUBE get pods -A

--- "k8s Describe Pods"
$KUBE describe pods -A

--- "k8s Node Status"
$KUBE describe node

--- "GPU Hardware"
lshw -C Display

--- "GPU Kernel Module"
modinfo nvidia | grep ^version

--- "GPU"
nvidia-smi

--- "Resource Health"
if require_microk8s_kubeconfig; then
    check_system "${HELM_RELEASE_NAME:-kaapana-admin-chart}" "$HELM_NAMESPACE"
    check_system kaapana-platform-chart "$HELM_NAMESPACE"
    check_system "${PLATFORM_PREFIX}-project-admin" "$ADMIN_NAMESPACE"
fi

--- "END"
}

### MAIN programme body:
main $@
