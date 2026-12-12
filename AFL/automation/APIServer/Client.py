import requests,uuid,time,copy,inspect,io,os,json
import logging
from AFL.automation.shared import serialization
try:
    from AFL.automation.shared.ServerDiscovery import ServerDiscovery
except ModuleNotFoundError:
    pass
class Client:
    '''
    Communicate with APIServer 

    This class provides an interface to generate HTTP REST requests that are sent to
    an APIServer, monitor the status of those requests, and retrieve the results of
    those requests.  It is intended to be used as a client to the APIServer class.
    '''

    def __init__(self,ip=None,port='5000',username=None,interactive=False,*,password=None):
        if ip is None:
            raise ValueError('ip (server address) must be specified')
        #trim trailing slash if present
        if ip[-1] == '/':
            ip = ip[:-1]
        self.ip = ip
        self.port = port
        self.url = f'http://{ip}:{port}'
        self.interactive=interactive
        self.cached_queue = None
        self.queue_iteration = None
        self.supports_queue_iteration = False
        self.headers = {}
        try:
            import AFL.automation.shared.widgetui
            import IPython
        except ImportError:
            pass
        else:
            #Client.ui = AFL.automation.shared.widgetui.client_construct_ui
            setattr(Client,'ui',AFL.automation.shared.widgetui.client_construct_ui)
        if username is not None:
            if password is None:
                self.login(username)
            else:
                self.login(username, password=password)


    @classmethod
    def from_server_name(cls,server_name,**kwargs):
        sd = ServerDiscovery()
        address = ServerDiscovery.sa_discover_server_by_name(server_name)[0]
        (address,port) = address.split(':')
        return cls(ip=address,port=port,**kwargs)

    def logged_in(self):
        url = self.url + '/login_test'
        response = requests.get(url,headers=self.headers)
        if response.status_code == 200:
            return True
        else:
            logging.error(response.content)
            return False

    def login(self, username, populate_commands=True, *, password=None):
        """Log in with an explicit password or AFL_CLIENT_PASSWORD."""
        if password is None:
            password = os.environ.get('AFL_CLIENT_PASSWORD')
        if not isinstance(username, str) or not username.strip():
            raise ValueError('A non-empty API username is required')
        if not isinstance(password, str) or not password.strip():
            raise ValueError('Set AFL_CLIENT_PASSWORD or pass password= to Client.login')
        url = self.url + '/login'
        response = requests.post(url, json={'username': username, 'password': password})
        if response.status_code != 200:
            raise RuntimeError(f'Login failed with HTTP status {response.status_code}')
        self.token  = response.json()['token']
        self.headers = {'Authorization':'Bearer {}'.format(self.token)}
        if populate_commands:
            self.get_queued_commands()
            self.get_unqueued_commands()
        try:
            response = requests.post(self.url + '/get_queue_iteration',headers=self.headers)
            self.supports_queue_iteration = True
        except Exception as e:
            self.supports_queue_iteration = False

    def driver_status(self):
        response = requests.get(self.url+'/driver_status',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to driver_status command failed with status_code {response.status_code}\n{response.text}')
        return response.json()
    def get_queue(self):
        if self.supports_queue_iteration:
            server_queue_iteration = requests.get(self.url+'/get_queue_iteration',headers=self.headers).json()
            if server_queue_iteration != self.queue_iteration:
                # the queue in our store is not so fresh, need to update it
                self.cached_queue = requests.get(self.url + '/get_queue?with_iteration=1',headers=self.headers).json()
                self.queue_iteration = self.cached_queue.pop(0)
            return self.cached_queue
        else:
            response = requests.get(self.url+'/get_queue',headers=self.headers)
            if response.status_code != 200:
                raise RuntimeError(f'API call to set_queue_mode command failed with status_code {response.status_code}\n{response.text}')
            return response.json()

    def wait(self,target_uuid=None,interval=0.1,for_history=True,first_check_delay=5.0):
        time.sleep(first_check_delay)
        while True:
            try:
                response = requests.get(self.url+'/get_queue',headers=self.headers,timeout=15)
            except (TimeoutError,requests.exceptions.ConnectionError) as e:
                continue
            history,running,queued = response.json()
            if target_uuid is not None:
                if for_history:
                    if any([str(task['uuid'])==str(target_uuid) for task in history]):
                        break
                else:
                    if not any([str(task['uuid'])==str(target_uuid) for task in running+queued]):
                        break

            else:
                if len(running+queued)==0:
                    break
            time.sleep(interval)

        # Return the completed task that was requested, including verified
        # Tiled write metadata when the server has a DataTiled backend.
        if target_uuid is not None:
            completed_task = next(
                task for task in reversed(history)
                if str(task['uuid']) == str(target_uuid)
            )
            return completed_task['meta']
        return history[-1]['meta']

    def get_quickbar(self):
        response = requests.get(self.url+'/get_quickbar',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to get_queued_commands command failed with status_code {response.status_code}\n{response.text}')

        return response.json()

    def server_cmd(self,cmd,**kwargs):
        json=kwargs
        response = requests.get(self.url+'/'+cmd,headers=self.headers,json=json)
        if response.status_code != 200:
            raise RuntimeError(f'API call to server command failed with status_code {response.status_code}\n{response.text}')
        return response.json()

    def enqueued_base(self,**kwargs):
        return self.enqueue(**kwargs)
    
    def unqueued_base(self,**kwargs):
        response = requests.get(self.url+'/'+kwargs['endpoint'],headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to set_queue_mode command failed with status_code {response.status_code}\n{response.text}')
        return response.json()

    def get_unqueued_commands(self,inherit_commands=True):
        response = requests.get(self.url+'/get_unqueued_commands',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to get_queued_commands command failed with status_code {response.status_code}\n{response.text}')
            
        if inherit_commands:
            #XXX Need to find a cleaner way to do this. It works reasonbly
            #XXX well, but it doesn't support tab completions
            for function_name,info in response.json().items():
                if hasattr(self.__class__, function_name):
                    continue
                parameters = []
                for parameter_name,default in info['kwargs']:
                    p = inspect.Parameter(parameter_name,inspect.Parameter.KEYWORD_ONLY,default=default)
                    parameters.append(p)
                function = lambda **kwargs: self.unqueued_base(endpoint=function_name,**kwargs)
                function.__name__ = function_name
                function.__doc__ = info['doc']
                function.__signature__ = inspect.signature(self.enqueued_base).replace(parameters=parameters)
                setattr(self,function_name,function)
                
        return response.json()
        
    def get_queued_commands(self,inherit_commands=True):
        response = requests.get(self.url+'/get_queued_commands',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to get_queued_commands command failed with status_code {response.status_code}\n{response.text}')

        if inherit_commands:
            #XXX Need to find a cleaner way to do this. It works reasonbly
            #XXX well, but it doesn't support tab completions
            for function_name,info in response.json().items():
                if hasattr(self.__class__, function_name):
                    continue
                parameters = []
                for parameter_name,default in info['kwargs']:
                    p = inspect.Parameter(parameter_name,inspect.Parameter.KEYWORD_ONLY,default=default)
                    parameters.append(p)
                function = lambda **kwargs: self.enqueued_base(task_name=function_name,**kwargs)
                function.__name__ = function_name
                function.__doc__ = info['doc']
                function.__signature__ = inspect.signature(self.enqueued_base).replace(parameters=parameters)
                setattr(self,function_name,function)

        return response.json()

    def enqueue(self,interactive=None,**kwargs):
        if interactive is None:
            interactive = self.interactive
        if 'params' in kwargs:
            additional_kwargs = kwargs['params']()
            del kwargs['params']
            kwargs.update(additional_kwargs)
        json=kwargs
        response = requests.post(self.url+'/enqueue',headers=self.headers,json=json)
        if response.status_code != 200:
            raise RuntimeError(f'API call to enqueue command failed with status_code {response.status_code}\n{response.text}')
        task_uuid = str(response.text)
        if interactive:
            meta = self.wait(target_uuid=task_uuid,first_check_delay=0.5)
            if meta['exit_state']=='Error!':
                logging.error(meta['return_val'])
            return meta
        else:
            return task_uuid

    def set_config(self,interactive=None,**kwargs):
        return self.enqueue(interactive=interactive,task_name='set_config',**kwargs)

    def get_config(self,name,print_console=True,interactive=None):
        if name == 'all':
            return self.enqueue(interactive=interactive,task_name='get_configs',print_console=print_console)
        else:
            return self.enqueue(interactive=interactive,task_name='get_config',name=name,print_console=print_console)
   

    def get_server_time(self):
        response = requests.get(self.url+'/get_server_time',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to enqueue command failed with status_code {response.status_code}\n{response.text}')
        return response.text
   
    def query_driver(self,**kwargs):
        json=kwargs
        response = requests.get(self.url+'/query_driver',headers=self.headers,json=json)
        if response.status_code != 200:
            raise RuntimeError(f'API call to query_driver command failed with status_code {response.status_code}\n{response.text}')
        return response.text

    def tiled_upload_dataset(
        self,
        dataset=None,
        filepath=None,
        upload_bytes=None,
        filename='',
        file_format='',
        coordinate_column='',
        metadata=None,
        delimiter='',
        comment_prefix='',
        last_comment_as_header=False,
        **metadata_fields,
    ):
        """Upload xarray/csv/tsv/dat payloads to /tiled_upload_data using multipart form-data.

        Exactly one of dataset/filepath/upload_bytes must be provided.
        """
        provided_sources = [dataset is not None, filepath is not None, upload_bytes is not None]
        if sum(provided_sources) != 1:
            raise ValueError('Provide exactly one of dataset, filepath, or upload_bytes')

        payload_bytes = upload_bytes
        payload_filename = filename

        if dataset is not None:
            try:
                import xarray as xr
            except ImportError as exc:
                raise RuntimeError('xarray is required to upload dataset objects') from exc
            if not isinstance(dataset, xr.Dataset):
                raise TypeError('dataset must be an xarray.Dataset')
            if not payload_filename:
                payload_filename = 'dataset.nc'
            stream = io.BytesIO()
            dataset.to_netcdf(stream)
            payload_bytes = stream.getvalue()
        elif filepath is not None:
            with open(filepath, 'rb') as f:
                payload_bytes = f.read()
            if not payload_filename:
                payload_filename = os.path.basename(filepath)
        elif upload_bytes is not None and not payload_filename:
            payload_filename = 'upload.dat'

        if not isinstance(payload_bytes, (bytes, bytearray)):
            raise TypeError('upload payload must be bytes')

        form = {
            'file_format': file_format,
            'coordinate_column': coordinate_column,
            'delimiter': delimiter,
            'comment_prefix': comment_prefix,
            'last_comment_as_header': str(bool(last_comment_as_header)).lower(),
        }

        if metadata is not None:
            if isinstance(metadata, dict):
                form['metadata'] = json.dumps(metadata)
            else:
                form['metadata'] = str(metadata)

        for key, value in metadata_fields.items():
            if value is None:
                continue
            form[key] = str(value)

        files = {
            'file': (payload_filename, bytes(payload_bytes)),
        }

        response = requests.post(
            self.url + '/tiled_upload_data',
            headers=self.headers,
            files=files,
            data=form,
        )
        if response.status_code != 200:
            raise RuntimeError(
                f'API call to tiled_upload_data failed with status_code {response.status_code}\n{response.text}'
            )
        return response.json()

    def reset_queue_daemon(self):
        response = requests.post(self.url+'/reset_queue_daemon',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to reset_queue_daemon command failed with status_code {response.status_code}\n{response.text}')
        
    def pause(self,state):
        json={'state':state}
        response = requests.post(self.url+'/pause',headers=self.headers,json=json)
        if response.status_code != 200:
            raise RuntimeError(f'API call to pause command failed with status_code {response.status_code}\n{response.text}')
        
    def clear_queue(self):
        response = requests.post(self.url+'/clear_queue',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to clear_queue command failed with status_code {response.status_code}\n{response.text}')

    def clear_history(self):
        response = requests.post(self.url+'/clear_history',headers=self.headers)
        if response.status_code != 200:
            raise RuntimeError(f'API call to clear_history command failed with status_code {response.status_code}\n{response.text}')

    def debug(self,state):
        json={'state':state}
        response = requests.post(self.url+'/debug',headers=self.headers,json=json)
        if response.status_code != 200:
            raise RuntimeError(f'API call to debug command failed with status_code {response.status_code}\n{response.text}')

    def halt(self):
        response = requests.post(self.url+'/halt',headers=self.headers,json={})
        if response.status_code != 200:
            raise RuntimeError(f'API call to halt command failed with status_code {response.status_code}\n{response.content}')

    def queue_state(self):
        response = requests.get(self.url+'/queue_state',headers=self.headers,json={})
        if response.status_code != 200:
            raise RuntimeError(f'API call to queue_state command failed with status_code {response.status_code}\n{response.content}')
        return response
    
    
    def remove_item(self,uuid):
        response = requests.post(self.url+'/remove_item',headers=self.headers,json={'uuid':uuid})
        if response.status_code != 200:
            raise RuntimeError(f'API call to remove_item command failed with status_code {response.status_code}\n{response.content}')
        return response
    
    
    def move_item(self,uuid,pos):
        response = requests.post(self.url+'/move_item',headers=self.headers,json={'uuid':uuid,'pos':pos})
        if response.status_code != 200:
            raise RuntimeError(f'API call to move_item command failed with status_code {response.status_code}\n{response.content}')
        return response

    def set_driver_object(self,**kw):
        json = {}
        for name,value in kw.items():
            value = serialization.serialize(value)
            json[name] = value
        response = requests.post(self.url+'/set_driver_object',headers=self.headers,json=json)
        return response

    def get_driver_object(self,name):
        json = {'name':name}
        response = requests.get(self.url+'/get_driver_object',headers=self.headers,json=json)
        return serialization.deserialize(response.json()['obj'])

    def deposit_obj(self, obj, uid=None):
        '''
        Deposit an object in the dropbox
        obj : object, the object to deposit
        id : str, the uuid to deposit the object under
        if not specified, a new uuid will be generated

        '''
        json = {}
        if uid is None:
            uid = 'DB-' + str(uuid.uuid4())
        json['uuid'] = uid
        json['obj'] = serialization.serialize(obj)
        # print(json)
        response = requests.post(self.url + '/deposit_obj', headers=self.headers, json=json)
        return response.content.decode('UTF-8')

    def retrieve_obj(self, uid,delete=True):
        '''
        Retrieve an object from the dropbox
        id : str, the uuid of the object to retrieve
        delete : bool, if True, delete the object after retrieving

        '''
        json = {'uuid':uid,'delete':delete}
        response = requests.get(self.url + '/retrieve_obj', headers=self.headers, json=json)
        if response.status_code == 404:
            raise KeyError('invalid uuid')
        elif response.status_code != 200:
            raise Exception(f'server-side error: {response.status_code}')
        else:
            return serialization.deserialize(response.json()['obj'])

    def set_object(self,serialize=True,**kw):
        json = {}
        json['task_name'] = 'set_object'
        if serialize:
            json['serialized'] = True
            
        for name,value in kw.items():
            if serialize:
                value = serialization.serialize(value)
            json[name] = value
        self.enqueue(**json)
        
    def get_object(self,name,serialize=True):
        json = {}
        json['task_name']  = 'get_object'
        json['name']  = name
        json['interactive']  = True
        json['serialize']  = serialize
        retval = self.enqueue(**json)
        if serialize:
            obj = serialization.deserialize(retval['return_val'])
        else:
            obj = retval['return_val']
        return obj

    def __str__(self):
        if self.logged_in():
            return f'APIServer Client(ip={self.ip},port={self.port}), connected'
        else:
            return f'APIServer Client(ip={self.ip},port={self.port}), disconnected'
