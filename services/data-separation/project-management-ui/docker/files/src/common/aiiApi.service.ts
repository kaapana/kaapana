import axios, { AxiosResponse, AxiosRequestConfig, RawAxiosRequestHeaders } from 'axios';

const ACCESS_INFORMATION_BACKEND = import.meta.env.VITE_APP_ACCESS_INFORMATION_BACKEND || '/aii/';
const KAAPANA_PLUGIN = import.meta.env.VITE_APP_KAAPANA_PLUGIN || '/flow/kaapana/api/';
const KUBE_HELM = import.meta.env.VITE_APP_KUBE_HELM || '/kube-helm-api/';


const client = axios.create({
    baseURL: ACCESS_INFORMATION_BACKEND,
});

const kaapanaPluginClient = axios.create({
    baseURL: KAAPANA_PLUGIN,
});

const kubeHelmClient = axios.create({
    baseURL: KUBE_HELM,
});

const token = "";

function get_project_header() {
    if (typeof document === "undefined") {
        return null;
    }

    const projectCookie = document.cookie
        .split("; ")
        .find((cookie) => cookie.startsWith("Project="));

    if (!projectCookie) {
        return null;
    }

    return decodeURIComponent(projectCookie.slice("Project=".length));
}

function header_with_auth_token(header_dict: any) {
    // Forward the selected project explicitly so kube-helm can inject
    // project-scoped Helm values even when the auth proxy does not add it.
    const project = get_project_header();
    if (project) {
        header_dict["Project"] = project;
    }
    if (token) {
        header_dict['Authorization'] = `Bearer ${token}`;
    }
    return header_dict
}

const kubeHelmGet = async function (suburl: string) {
    try {
        const response: AxiosResponse = await kubeHelmClient.get(
            suburl,
            {
                headers: header_with_auth_token({})
            }
        );
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        }
        
    } catch (error: unknown) {
        throw error;
    }
}

const kubeHelmPost = async function (suburl: string, data: Object) {
    const config: AxiosRequestConfig = {
        headers: header_with_auth_token({
        'Accept': 'application/json',
        }) as RawAxiosRequestHeaders,
    };

    try {
        const response: AxiosResponse = await kubeHelmClient.post(suburl, data, config);
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        } 
      } catch (error: unknown) {
        throw error;
      }
}


const kaapanaPluginGet = async function (suburl: string) {
    try {
        const response: AxiosResponse = await kaapanaPluginClient.get(
            suburl,
            {
                headers: header_with_auth_token({})
            }
        );
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        }
        
    } catch (error: unknown) {
        throw error;
    }
}

const aiiApiGet = async function (suburl: string) {
    try {
        const response: AxiosResponse = await client.get(
            suburl,
            {
                headers: header_with_auth_token({})
            }
        );
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        }
        
    } catch (error: unknown) {
        throw error;
    }
}

const aiiApiPost = async function (suburl: string, data: Object) {
    const config: AxiosRequestConfig = {
        headers: header_with_auth_token({
        'Accept': 'application/json',
        }) as RawAxiosRequestHeaders,
    };

    try {
        const response: AxiosResponse = await client.post(suburl, data, config);
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        } 
      } catch (error: unknown) {
        throw error;
      }
}

const aiiApiPut = async function (suburl: string, params: Object, data: Object = {}) {
    const config: AxiosRequestConfig = {
        headers: header_with_auth_token({}),
        params: params
    };

    try {
        const response: AxiosResponse = await client.put(
            suburl, 
            data,
            config,          
        );
        if (response.status === 200) {
            return response.data;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        } 
      } catch (error: unknown) {
        throw error;
      }
}

const aiiApiDelete = async function (suburl: string, params: Object= {}, data:Object={}) {
    const config: AxiosRequestConfig = {
        headers: header_with_auth_token({}),
        data: data,
        params: params
    };
    try {
        const response: AxiosResponse = await client.delete(
            suburl,
            config,
        );
        if (response.status === 200) {
            return response.data;
        } else if (response.status === 204) {
            return response;
        } else {
            throw new Error(response.status + " Error, Error Message: " + response.statusText);
        }
        
    } catch (error: unknown) {
        throw error;
    }
}

export {aiiApiGet, aiiApiPost, aiiApiPut, aiiApiDelete, kaapanaPluginGet, kubeHelmGet, kubeHelmPost};
