from flask import Flask, redirect, render_template, request, jsonify, send_file, send_from_directory

from flask_cors import CORS
from jinja2 import ChoiceLoader, FileSystemLoader

#authentication module
from flask_jwt_extended import (
    JWTManager, verify_jwt_in_request, create_access_token,
    create_refresh_token,
    get_jwt_identity, set_access_cookies,
    set_refresh_cookies, unset_jwt_cookies
)



import datetime,requests,subprocess,shlex,os,time
import threading,queue,logging,json,pathlib,uuid

try:
    from waitress import serve as wsgi_serve
    _HAVE_WAITRESS = True
    # Silence verbose logging from waitress which can flood the console
    logging.getLogger("waitress").setLevel(logging.ERROR)
except ImportError:
    _HAVE_WAITRESS = False

from logging import FileHandler

from AFL.automation.APIServer.QueueDaemon import QueueDaemon
from AFL.automation.APIServer.LoggerFilter import LoggerFilter
from AFL.automation.APIServer.CAStatusPublisher import CAStatusPublisher

from AFL.automation.shared.MutableQueue import MutableQueue
from AFL.automation.shared.utilities import listify
from AFL.automation.shared import serialization

import warnings
import functools
from hmac import compare_digest

try:
#this import block is all for the web-ui unqueued rendering code
    import bokeh
    import bokeh.plotting
    from bokeh.resources import INLINE
    from bokeh.core.templates import JS_RESOURCES
    from bokeh.core.templates import CSS_RESOURCES
    from PIL import Image
    from matplotlib import cm
    import io
    import numpy as np
    from distutils.util import strtobool
except (ModuleNotFoundError,ImportError):
    warnings.warn('Plotting imports failed! Live data plotting will not work on this server.',stacklevel=2)

try:
    import socket
    from zeroconf import IPVersion, ServiceInfo, Zeroconf
    _ADVERTISE_ZEROCONF=True
except (ModuleNotFoundError,ImportError):
    warnings.warn('Could not import zeroconf! Network autodiscovery will not work on this server.',stacklevel=2)
    _ADVERTISE_ZEROCONF=False

def _auth_unavailable():
    return jsonify({'msg': 'API authentication is not configured'}), 503


def _auth_required(method):
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        if not self._auth_enabled:
            return _auth_unavailable()
        verify_jwt_in_request()
        return method(self, *args, **kwargs)
    return wrapped


class APIServer:
    def __init__(self,name,data = None,experiment='Development',contact='tbm@nist.gov',index_template='server_page/index.html',new_index_template='server_page/index-new.html',plot_template='simple-bokeh.html',afl_home=None):
        self.name = name
        self.experiment = experiment
        self.contact = contact
        self.index_template = index_template
        self.new_index_template = new_index_template
        self.plot_template = plot_template
        self.data = data
        self.afl_home = afl_home

        self.logger_filter= LoggerFilter('get_queue','queue_state','driver_status','get_server_time','get_info')

        # allows the flask server to find the static and templates directories
        root_path = pathlib.Path(__file__).parent.absolute()
        self.app = Flask(name,root_path=root_path)

        # App entrypoints and shared assets now live under AFL/automation/apps.
        self.apps_path = pathlib.Path(__file__).parent.parent / "apps"
        template_paths = [self.apps_path]
        loaders = []
        if self.app.jinja_loader is not None:
            loaders.append(self.app.jinja_loader)
        loaders.extend(
            FileSystemLoader(str(path))
            for path in template_paths
            if path.exists()
        )
        self.app.jinja_loader = ChoiceLoader(loaders)
        self.app.add_url_rule('/static/apps/<path:filename>', 'apps_static', self._serve_apps_static)
        self.init_logging()

        self.queue_daemon = None
        self._configure_auth()
        self.jwt = JWTManager(self.app)

        # CORS may have to come after JWTManager
        self.cors = CORS(self.app)

    def _configure_auth(self):
        names = ('AFL_API_JWT_SECRET_KEY', 'AFL_API_USERNAME', 'AFL_API_PASSWORD')
        values = [os.environ.get(name) for name in names]
        self._auth_enabled = any(value is not None for value in values)
        if not self._auth_enabled:
            self.app.logger.warning(
                'API authentication is not configured; login and JWT-protected routes are disabled.'
            )
            return

        for name, value in zip(names, values):
            if not value or not value.strip():
                raise ValueError(f'{name} must be set when API authentication is configured')
        key, username, password = values
        if len(key.encode('utf-8')) < 32:
            raise ValueError('AFL_API_JWT_SECRET_KEY must be at least 32 bytes')
        self.app.config['JWT_SECRET_KEY'] = key
        self.app.config['JWT_ACCESS_TOKEN_EXPIRES'] = datetime.timedelta(minutes=15)
        self._auth_username = username.encode('utf-8')
        self._auth_password = password.encode('utf-8')

    def _serve_apps_static(self, filename):
        return send_from_directory(self.apps_path, filename)

    @staticmethod
    def _static_endpoint_name(subpath):
        normalized = subpath.strip('/').replace('/', '_').replace('-', '_')
        return f'static_{normalized}'

    def _render_app_template(self, template_name, **kwargs):
        return render_template(template_name, **kwargs), 200


    def create_queue(self,driver,add_unqueued=True, start_ca=False, ca_prefix=None, ca_port=5064):
        self.history = []
        self.task_queue = MutableQueue()
        self.driver     = driver
        self.driver.app = self.app
        # ``init_logging`` runs before a driver is available.  Apply the
        # driver's persistent setting once the server and driver are paired.
        self.driver._set_log_level(self.driver.config.get('log_level', 'DEBUG'))
        self.driver.data = self.data
        if self.driver.dropbox is None:
            self.driver.dropbox = {}
        self.driver._queue = self.task_queue
        self._add_driver_static_routes()
        self.queue_daemon = QueueDaemon(self.app,driver,self.task_queue,self.history,data = self.data)

        if start_ca:
            if ca_prefix is None:
                ca_prefix = f"AFL:{self.name}:"
            self.ca_publisher = CAStatusPublisher(self.queue_daemon, prefix=ca_prefix, port=ca_port)
            self.ca_publisher.start()

        if add_unqueued:
            self.add_unqueued_routes()


    def reset_queue_daemon(self,driver=None):
        if driver is not None:
            self.driver=driver
        self.queue_daemon.terminate()
        self.create_queue(self.driver)
        return 'Success',200
    def advertise_zeroconf(self,**kwargs):
        if 'port' not in kwargs.keys():
            port = 5000
        else:
            port = kwargs['port']
        properties = {
                        'system_info': 'AFL',
                        'driver_name': self.queue_daemon.driver.name,
                        'server_name': self.name,
                        'contact': self.contact,
                        'driver_parents': repr(self.queue_daemon.driver.__class__.__mro__).encode('utf-8')[:150].decode('utf-8',errors='ignore')
                        # other stuff here, AFL system serial, etc.
                        }
        print(properties)
        self.zeroconf_info = ServiceInfo(
            "_aflhttp._tcp.local.",
            f"{self.queue_daemon.driver.name}._aflhttp._tcp.local.",
            addresses=[socket.inet_aton("127.0.0.1")],
            port=port,
            properties= properties,
            server=f"{socket.gethostname()}.local.",
         )
        self.zeroconf = Zeroconf(ip_version=IPVersion.All)
        self.zeroconf.register_service(self.zeroconf_info)
        self.app.logger.info("Started mDNS service advertisement.")

    def run(self, use_waitress=None, **kwargs):
        if self.queue_daemon is None:
            raise ValueError('create_queue must be called before running server')
        if _ADVERTISE_ZEROCONF:
            try:
                self.advertise_zeroconf(**kwargs)
            except Exception as e:
                self.app.logger.warning(f'failed while trying to start zeroconf {e}, continuing')
        # before_first_request was removed in Flask >=3.0, so run init here
        # to start the queue daemon before the server begins serving.
        self.init()
        try:
            if use_waitress is None:
                use_waitress = _HAVE_WAITRESS

            if use_waitress:
                if not _HAVE_WAITRESS:
                    raise RuntimeError("waitress is not installed")
                kwargs.setdefault('threads', 1)
                wsgi_serve(self.app, **kwargs)
            else:
                kwargs.setdefault('use_debugger', False)
                kwargs.setdefault('debug', False)
                kwargs.setdefault('use_reloader', False)
                self.app.run(**kwargs)
        finally:
            if _ADVERTISE_ZEROCONF:
                self.zeroconf.unregister_service(self.zeroconf_info)
                self.zeroconf.close()

    def run_threaded(self, start_thread=True, use_waitress=None, **kwargs):
        if self.queue_daemon is None:
            raise ValueError('create_queue must be called before running server')
        if _ADVERTISE_ZEROCONF:
            self.advertise_zeroconf(**kwargs)

        if use_waitress is None:
            use_waitress = _HAVE_WAITRESS

        if use_waitress:
            if not _HAVE_WAITRESS:
                raise RuntimeError("waitress is not installed")
            kwargs.setdefault('threads', 1)
            target = functools.partial(wsgi_serve,self.app)
        else:
            kwargs.setdefault('use_debugger', False)
            kwargs.setdefault('debug', False)
            kwargs.setdefault('use_reloader', False)
            target = self.app.run

        # before_first_request was removed in Flask >=3.0, so run init here
        # to start the queue daemon before the server begins serving.
        self.init()

        thread = threading.Thread(target=target,daemon=True,kwargs=kwargs)
        
        if start_thread:
            thread.start()
        else:
            return thread

    def add_standard_routes(self):
        self.app.add_url_rule('/','index_new',self.index_new)
        self.app.add_url_rule('/new','index_new',self.index_new)
        self.app.add_url_rule('/old','index',self.index)
        self.app.add_url_rule('/app','app',self.webapp)
        self.app.add_url_rule('/webapp','webapp',self.webapp)
        self.app.add_url_rule('/jupyterlite', 'jupyterlite', self.jupyterlite)
        self.app.add_url_rule('/static/config.html', 'static_config', self.config_editor)
        self.app.add_url_rule('/static/config-retro.html', 'static_config_retro', self.config_editor_retro)
        self.app.add_url_rule('/static/status.html', 'static_status', self.status_app)
        self.app.add_url_rule('/static/jl/index.html', 'static_jupyterlite_index', self.jupyterlite)
        self.app.add_url_rule('/enqueue','enqueue',self.enqueue,methods=['POST'])
        self.app.add_url_rule('/query_driver','query_driver',self.query_driver,methods=['GET'])
        self.app.add_url_rule('/clear_queue','clear_queue',self.clear_queue,methods=['POST'])
        self.app.add_url_rule('/clear_history','clear_history',self.clear_history,methods=['POST'])
        self.app.add_url_rule('/debug','debug',self.debug,methods=['POST'])
        self.app.add_url_rule('/pause','pause',self.pause,methods=['POST'])
        self.app.add_url_rule('/halt','halt',self.halt,methods=['POST'])
        self.app.add_url_rule('/get_queue','get_queue',self.get_queue,methods=['GET'])
        self.app.add_url_rule('/get_queue_iteration', 'get_queue_iteration', self.get_queue_iteration, methods=['GET'])
        self.app.add_url_rule('/queue_state','queue_state',self.queue_state,methods=['GET'])
        self.app.add_url_rule('/driver_status','driver_status',self.driver_status,methods=['GET'])
        self.app.add_url_rule('/login','login',self.login,methods=['POST'])
        self.app.add_url_rule('/login_test','login_test',self.login_test,methods=['GET','POST'])
        self.app.add_url_rule('/reset_queue_daemon','reset_queue_daemon',self.reset_queue_daemon,methods=['POST'])
        self.app.add_url_rule('/is_server_live','is_server_live',self.is_server_live,methods=['GET'])
        self.app.add_url_rule('/get_queued_commands','get_queued_commands',self.get_queued_commands,methods=['GET'])
        self.app.add_url_rule('/get_unqueued_commands','get_unqueued_commands',self.get_unqueued_commands,methods=['GET'])
        self.app.add_url_rule('/get_server_time','get_server_time',self.get_server_time,methods=['GET'])
        self.app.add_url_rule('/remove_item','remove_item',self.remove_item,methods=['POST'])
        self.app.add_url_rule('/move_item','move_item',self.move_item,methods=['POST'])
        self.app.add_url_rule('/get_info','get_info',self.get_info,methods=['GET'])
        self.app.add_url_rule('/reorder_queue','reorder_queue',self.reorder_queue,methods=['POST'])
        self.app.add_url_rule('/remove_items','remove_items',self.remove_items,methods=['POST'])
        self.app.add_url_rule('/get_quickbar','get_quickbar',self.get_quickbar,methods=['POST','GET'])
        self.app.add_url_rule('/set_driver_object','set_driver_object',self.set_driver_object,methods=['POST','GET'])
        self.app.add_url_rule('/get_driver_object','get_driver_object',self.get_driver_object,methods=['POST','GET'])
        self.app.add_url_rule('/deposit_obj', 'deposit_obj', self.deposit_obj,
                              methods=['POST', 'GET'])
        self.app.add_url_rule('/retrieve_obj', 'retrieve_obj', self.retrieve_obj,
                              methods=['POST', 'GET'])
        self.app.add_url_rule('/tiled_upload_data', 'tiled_upload_data', self.tiled_upload_data,
                              methods=['POST'])

        # self.init is now called from run()/run_threaded due to Flask 3 removal
        # of the before_first_request hook

    def get_info(self):
        '''Live, status page of the robot'''
        #self.app.logger.error(print(self.get_queue()[0].json))
        kw = {}
        kw['queue']       = self.get_queue()[0].json
        kw['contact']     = self.contact
        kw['experiment']  = self.experiment
        kw['queue_state'] = self.queue_state()[0]
        kw['name']        = self.name
        kw['driver']    = self.queue_daemon.driver.name
        return jsonify(kw),200

    def get_quickbar(self):
        '''
        Return the functions, params, and defaults to be shown in this server's quickbar
        '''
        self.driver.refresh_quickbar()
        return jsonify(self.driver.quickbar.function_info),200

    def is_server_live(self):
        self.app.logger.debug("Server is live.")
        return "OK", 200

    def get_unqueued_commands(self):
        return jsonify(self.driver.unqueued.function_info),200

    def get_queued_commands(self):
        return jsonify(self.driver.queued.function_info),200

    def _add_driver_static_routes(self):
        '''Serve any extra static directories defined by the driver.
        
        This method creates Flask routes for each directory specified in the driver's
        static_dirs dictionary. Files are served under /static/{subpath}/ URLs and
        are accessible via HTTP GET requests.
        
        The method only creates routes for directories that actually exist on the
        filesystem. Non-existent directories are silently skipped.
        
        Example:
            If driver.static_dirs = {'docs': '/path/to/docs', 'assets': '/path/to/assets'}
            then files will be served at:
            - /static/docs/filename -> serves files from /path/to/docs/
            - /static/assets/filename -> serves files from /path/to/assets/
        '''
        for subpath, directory in getattr(self.driver, 'static_dirs', {}).items():
            directory = pathlib.Path(directory)
            if directory.exists():
                route = f'/static/{subpath}/<path:filename>'
                endpoint = self._static_endpoint_name(subpath)
                if endpoint in self.app.view_functions:
                    continue
                handler = lambda filename, directory=directory: send_from_directory(directory, filename)
                self.app.add_url_rule(route, endpoint, handler)

    def add_unqueued_routes(self):
        self.app.logger.info('Adding unqueued routes')
        for fn in self.driver.unqueued.functions:
            route = '/' + fn
            name = fn
            kwarg_add = self.driver.unqueued.decorator_kwargs[fn]
            response_function = None
            response_function = lambda fn=fn,kwarg_add=kwarg_add: self.render_unqueued(getattr(self.driver,fn),kwarg_add)
            self.app.logger.debug(f'Adding route {route} for function named {name} with baked-in kwargs {kwarg_add}')
            self.app.add_url_rule(route,name,response_function,methods=['GET'])

    def _make_json_safe(self, value):
        """Convert common scientific-Python values into Flask JSON values."""
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, pathlib.Path):
            return str(value)
        if isinstance(value, dict):
            return {self._make_json_safe(key): self._make_json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self._make_json_safe(item) for item in value]
        if hasattr(value, 'item'):
            try:
                return self._make_json_safe(value.item())
            except Exception:
                pass
        if hasattr(value, 'tolist'):
            try:
                return self._make_json_safe(value.tolist())
            except Exception:
                pass
        if hasattr(value, 'items'):
            try:
                return {self._make_json_safe(key): self._make_json_safe(item) for key, item in value.items()}
            except Exception:
                pass
        if hasattr(value, '__iter__') and not isinstance(value, (bytes, bytearray)):
            try:
                return [self._make_json_safe(item) for item in list(value)]
            except Exception:
                pass
        try:
            return str(value)
        except Exception:
            return repr(value)

    def _normalize_driver_task(self, task):
        if task is None:
            return {}
        normalized = {}
        for key, value in dict(task).items():
            if isinstance(value, (list, tuple)) and len(value) == 1:
                value = value[0]
            if isinstance(value, str):
                value = value.strip()
            normalized[key] = value
        return normalized

    def query_driver(self):
        task = request.get_json(silent=True)
        if task is None:
            task = request.args
        task = self._normalize_driver_task(task)

        self.app.logger.info(f'Request for {request.args}')
        if 'r' in task:
            fn_name = task['r']
            if fn_name in self.driver.unqueued.functions:
                call_kwargs = dict(task)
                call_kwargs.pop('r', None)
                try:
                    result = getattr(self.driver, fn_name)(**call_kwargs)
                    return self._make_json_safe(result),200
                except Exception as exc:
                    self.app.logger.exception('Driver query failed for %s', fn_name)
                    return {'status': 'error', 'route': fn_name, 'message': str(exc)},500
            else:
                return {
                    'status': 'error',
                    'route': fn_name,
                    'message': 'No such task found as an unqueued function in driver',
                    'available_routes': sorted(self.driver.unqueued.functions),
                },404
        else:
            return {'status': 'error', 'message': 'No task specified, add argument r=task to get result'},404



    def init_logging(self,toaddrs=None):
        self.app.logger.setLevel(level=logging.DEBUG)
        # Flask installs its own stream handler.  Do not also pass the same
        # record to a root handler (for example one installed by IPython),
        # which would print every server message twice with two formats.
        self.app.logger.propagate = False

        # SMTP email handling has been removed. The `toaddrs` argument is now
        # ignored and retained only for backwards compatibility.
        resolved_afl_home = self.afl_home if self.afl_home is not None else os.environ.get('AFL_HOME')
        if resolved_afl_home is None or str(resolved_afl_home).strip() == '':
            resolved_afl_home = pathlib.Path.home() / '.afl'
        path = pathlib.Path(resolved_afl_home).expanduser()
        path.mkdir(exist_ok=True,parents=True)
        filepath = path / f'{self.name}.log'
        filepath = filepath.resolve()

        # ``init_logging`` is called during construction and is also called by
        # legacy launchers.  Reuse the handler for this log file rather than
        # attaching a second one, which would write every record twice.
        file_handler = next(
            (
                handler for handler in self.app.logger.handlers
                if isinstance(handler, FileHandler)
                and pathlib.Path(handler.baseFilename).resolve() == filepath
            ),
            None,
        )
        if file_handler is None:
            file_handler = FileHandler(filepath)
            file_handler.setFormatter(logging.Formatter(
                    '[%(asctime)s] %(levelname)s in %(module)s: %(message)s'
                    ))
            self.app.logger.addHandler(file_handler)

        werkzeug_logger = logging.getLogger('werkzeug')
        if file_handler not in werkzeug_logger.handlers:
            werkzeug_logger.addHandler(file_handler)


    def index(self):
        '''
        Render the legacy status board
        '''
        self.app.logger.info('Serving index page')

        kw = {}
        kw['queue']        = self.get_queue()
        kw['queue_state']  = self.queue_state()
        kw['name']         = self.name
        kw['driver']       = self.queue_daemon.driver.name
        kw['useful_links'] = self.queue_daemon.driver.useful_links
        return render_template(self.index_template,**kw),200
    def index_new(self):
        '''
        Render the new driver UI
        '''
        self.app.logger.info('Serving index page')

        kw = {}
        kw['queue']        = self.get_queue()
        kw['queue_state']  = self.queue_state()
        kw['name']         = self.name
        kw['driver']       = self.queue_daemon.driver.name
        kw['useful_links'] = self.queue_daemon.driver.useful_links
        return render_template(self.new_index_template,**kw),200

    def webapp(self):
        '''
        Render the jquery webapp
        '''
        self.app.logger.info('Serving WebApp')

        return self._render_app_template('afl_app/webapp.html')

    def config_editor(self):
        return self._render_app_template('config_editor/config.html')

    def config_editor_retro(self):
        return self._render_app_template('config_editor/config-retro.html')

    def status_app(self):
        return self._render_app_template('status/status.html')

    def jupyterlite(self):
        return redirect('/static/jl/index.html')

    def render_unqueued(self,func,kwargs_add,**kwargs):
        '''Convert an unqueued return item into web-suitable output'''
        self.app.logger.info(f'Serving unqueued function: {func.__name__} received with decorator kwargs {kwargs_add}')
        kwargs.update(kwargs_add)
        # if request.json:
        #     kwargs.update(request.json)
        kwargs.update(request.args)
        render_hint = kwargs['render_hint'] if 'render_hint' in kwargs else None
        result = func(**kwargs)
        ##result = lambda: func(**kwargs)

        if render_hint is None: #try and infer what we should do based on the return type of func.
            res_probe = result[0] if (type(result) == list and len(result)>0) else result
            if type(res_probe) == np.ndarray:
                if res_probe.ndim == 1:
                    render_hint = '1d_plot'
                if res_probe.ndim == 2:
                    render_hint = '2d_img'
                else:
                    #how do we support a 3d array?  throw up our hands.
                    render_hint = 'raw'
            else:
                #don't do complicated rendering
                render_hint='raw'
        if render_hint == '1d_plot':
            return self.send_1d_plot(result,**kwargs) #lambda:
        elif render_hint == '2d_img':
            return self.send_array_as_jpg(result,**kwargs) #lambda:
        elif render_hint == 'raw':
            if type(result) is np.ndarray:
                result = result.tolist()
            return jsonify(result)
        elif render_hint == 'precomposed_svg':
            self.app.logger.info('Sending svg to browser')
            return send_file(result,mimetype='image/svg+xml')
        elif render_hint == 'precomposed_png':
            self.app.logger.info('Sending png to browser')
            return send_file(result,mimetype='image/png')
        elif render_hint == 'precomposed_jpeg':
            self.app.logger.info('Sending png to browser')
            return send_file(result,mimetype='image/jpeg')
        elif render_hint == 'html':
            self.app.logger.info('Sending raw html to browser')
            return result
        elif render_hint == 'netcdf':
            self.app.logger.info('Sending netcdf to browser')
            return send_file(result,download_name = 'dataset.nc',mimetype='application/netcdf')
        else:
            return "Error while rendering output",500

    def send_1d_plot(self,result,multi=False,**kwargs):
        if 'xlin' in kwargs:
            if type(kwargs['xlin']) is str:
                xlin = strtobool(kwargs['xlin'])
            else:
                xlin = kwargs['xlin']
            xmode = 'linear' if xlin else 'log'
        else:
            xmode = 'log'
        if 'ylin' in kwargs:
            if type(kwargs['ylin']) is str:
                ylin = strtobool(kwargs['ylin'])
            else:
                ylin = kwargs['ylin']
            ymode = 'linear' if ylin else 'log'
        else:
            ymode = 'log'


        TOOLS = 'pan,wheel_zoom,box_zoom,reset,save'

        title = kwargs['title'] if 'title' in kwargs else ''

        p = bokeh.plotting.figure(title=title,tools=TOOLS,x_axis_type=xmode,y_axis_type=ymode)
        p.xaxis.axis_label = kwargs['xlabel'] if 'xlabel' in kwargs else 'x'
        p.yaxis.axis_label = kwargs['ylabel'] if 'ylabel' in kwargs else 'y'

        if multi:
            for item in listify(result):
                p.scatter(item[0],item[1],marker='circle', size=2,
                    line_color='navy', fill_color='orange', alpha=0.5)
        else:
            p.scatter(result[0],result[1],marker='circle', size=2,
                    line_color='navy', fill_color='orange', alpha=0.5)
            if len(result)>2:
                band = bokeh.models.Band(base=result[1],
                                         upper=result[1]+result[2],
                                         lower=result[1]-result[2],
                                         level='underlay',
                                         fill_alpha=1.0,
                                         line_width=1,
                                         line_color='black')
                p.add_layout(band)

        bokeh_js = JS_RESOURCES.render(
                js_raw = INLINE.js_raw,
                js_files = INLINE.js_files,
        )
        bokeh_css = CSS_RESOURCES.render(
                css_raw = INLINE.css_raw,
                css_files = INLINE.css_files,
        )
        script,div = bokeh.embed.components(p)
        # return render_template(self.plot_template,script=script,div=div,title=title,plot_resources=plot_resources)
        return render_template(self.plot_template,script=script,div=div,title=title,bokeh_css=bokeh_css,bokeh_js=bokeh_js)

    def send_array_as_jpg(self,array,log_image=False,max_val=None,fillna=0.0,**kwargs):
        #img = Image.fromarray(array.astype('uint8'))
        #self.app.logger.info(type(array))
        array = np.nan_to_num(array,nan=fillna)
        #self.app.logger.info(str(array))
        if type(log_image) is str:
            log_image = strtobool(log_image)
        if log_image:
            array = np.ma.log(array).filled(0)
        if max_val is None:
            self.app.logger.info(f'Serving image, max val = {np.amax(array)}, min val = {np.amin(array)}, total cts = {np.sum(array)}')
            max_val = np.amax(array)
        else:
            max_val = float(max_val)


        array = array/max_val
        img = Image.fromarray(np.uint8(cm.viridis(array)*255)).convert('RGB')
        # create file-object in memory
        file_object = io.BytesIO()

        # write PNG in file-object
        img.save(file_object, 'jpeg')

        # move to beginning of file so `send_file()` it will read from start
        file_object.seek(0)
        return send_file(file_object, mimetype='image/jpeg')

    def queue_state(self):
        if self.queue_daemon.paused:
            state = 'Paused'
        elif self.queue_daemon.debug:
            state = 'Debug'
        elif self.queue_daemon.busy:
            state = 'Active'
        else:
            state = 'Ready'
        return state,200

    def driver_status(self):
        status = self.queue_daemon.driver.status()
        return jsonify(status),200

    def get_queue(self):
        data = request.args
        if 'with_iteration' in data:
            with_iteration = bool(data['with_iteration'])
        else:
            with_iteration = False
        output = [self.history,self.queue_daemon.running_task,list(self.task_queue.queue)]
        if with_iteration:
            output.insert(0,self.task_queue.iterationid())
        return jsonify(output),200
    def get_queue_iteration(self):
        return jsonify(self.task_queue.iterationid()),200

    @_auth_required
    def deposit_obj(self):
        '''
        Store an object named obj in the driver's dropbox
        If a uuid is provided, the object will be stored with that uuid
        Otherwise, a new uuid will be generated.
        In either case, the uuid will be returned to the client.
        '''
        task = request.json
        user = get_jwt_identity()
        obj = request.json['obj']
        self.app.logger.debug('deposit_obj called')
        if 'uuid' in request.json.keys():
            uid = request.json['uuid']
        else:
            uid = 'DB-' + str(uuid.uuid4())
        self.app.logger.info(f'{user} is storing an object w uuid {id} in driver dropbox')
        obj = serialization.deserialize(obj)
        if self.driver.dropbox is None:
            self.driver.dropbox = {}
        self.driver.dropbox[uid] = obj
        return uid,200

    @_auth_required
    def retrieve_obj(self):
        '''
        Retrieve an object from the driver's dropbox
        uuid specifies the object to retrieve
        delete specifies whether to delete the object after retrieval
        '''
        task = request.json
        user = get_jwt_identity()
        self.app.logger.info(f'{user} is getting an object with uuid {task["uuid"]} from driver, delete = {task["delete"]} ')
        if(task['uuid'] not in self.driver.dropbox.keys()):
            return 'Nothing in dropbox under this uuid',404
        result = self.driver.dropbox[task['uuid']]
        if 'delete' not in task.keys():
            delete = True
        else:
            delete = task['delete']
        if delete:
            del self.driver.dropbox[task['uuid']]
        result = serialization.serialize(result)
        return jsonify({'obj':result}),200

    def tiled_upload_data(self):
        """Upload an xarray/nc/csv/tsv/dat payload to Tiled via multipart form data."""
        upload_file = request.files.get('file')
        if upload_file is None:
            return jsonify({
                'status': 'error',
                'message': 'No file payload provided in form field "file".',
            }), 400

        upload_bytes = upload_file.read()
        if not upload_bytes:
            return jsonify({
                'status': 'error',
                'message': 'Uploaded file is empty.',
            }), 400

        form = request.form
        metadata_payload = form.get('metadata', '')

        upload_kwargs = {
            'upload_bytes': upload_bytes,
            'filename': upload_file.filename or '',
            'file_format': form.get('file_format', ''),
            'coordinate_column': form.get('coordinate_column', ''),
            'metadata': metadata_payload,
            'delimiter': form.get('delimiter', ''),
            'comment_prefix': form.get('comment_prefix', ''),
            'last_comment_as_header': form.get('last_comment_as_header', ''),
        }

        # Allow direct metadata fields in form without requiring JSON blob.
        metadata_keys = [
            'sample_name',
            'sample_uuid',
            'AL_campaign_name',
            'AL_uuid',
            'task_name',
            'driver_name',
        ]
        for key in metadata_keys:
            value = form.get(key, '')
            if value:
                upload_kwargs[key] = value

        result = self.driver.tiled_upload_dataset(**upload_kwargs)
        if isinstance(result, dict) and result.get('status') == 'success':
            return jsonify(result), 200

        if isinstance(result, dict):
            return jsonify(result), 400
        return jsonify({
            'status': 'error',
            'message': 'Unexpected response from tiled upload handler.',
        }), 500


    @_auth_required
    def set_driver_object(self):
        task = request.json
        user = get_jwt_identity()
        for name,obj in task.items():
            self.app.logger.info(f'{user} is setting an object named {name} in driver')
            obj = serialization.deserialize(obj)
            setattr(self.driver,name,obj)
        return 'Success!',200

    @_auth_required
    def get_driver_object(self):
        task = request.json
        user = get_jwt_identity()
        self.app.logger.info(f'{user} is getting an object named {task["name"]} from driver')
        result = getattr(self.driver,task['name'])
        result = serialization.serialize(result)
        return jsonify({'obj':result}),200

    @_auth_required
    def enqueue(self):
        task = request.json
        if 'queue_loc' in task:
            queue_loc = task['queue_loc']
            del task['queue_loc']
        else:
            #insert at back of queue
            queue_loc=self.task_queue.qsize()

        if 'uuid' in task:
            task_uuid = task['uuid']
            del task['uuid']
        else:
            task_uuid = 'QD-' + str(uuid.uuid4())
        
        user = get_jwt_identity()
        self.app.logger.info(f'{user} enqueued {request.json}')
        package = {'task':task,'meta':{},'uuid':task_uuid}
        package['meta']['queued'] = datetime.datetime.now().strftime('%m/%d/%y %H:%M:%S-%f')
        self.task_queue.put(package,queue_loc)

        return str(package['uuid']),200

    @_auth_required
    def reorder_queue(self):
        data = request.json
        prior_state = data['prior_state']
        reordered_queue = data['queue']
        matches = True
        
        self.app.logger.debug(prior_state)
        if prior_state != 'Paused':
            self.app.logger.info(f'Setting queue paused state to true')
            self.queue_daemon.paused = True
        
        temp_queue = list()
        for n in range(self.task_queue.qsize()):
            q_task = self.task_queue.queue[n] #server queue task
            task_found = False
            for i in range(len(reordered_queue)):
                rq_task = reordered_queue[i] #reordered queue task
                if rq_task['uuid'] == str(q_task['uuid']):
                    task_found = True
                    temp_queue.insert(i, q_task)
                    self.app.logger.debug(f'found {rq_task}')
            if task_found == False:
                matches = False
                self.app.logger.debug('failed')
                return 'Failed',400
        if matches:
            self.app.logger.debug('matched')
            self.task_queue.queue = temp_queue
            self.app.logger.debug(self.task_queue.queue)
            
        if prior_state != 'Paused':
            self.app.logger.info(f'Setting queue paused state to false')
            self.queue_daemon.paused = False
        
        return 'Success',200
        
    @_auth_required
    def remove_items(self):
        items = request.json
        for i in range(len(items)):
            self.app.logger.debug(f'remove {items[i]}')
            uuid = items[i]['uuid']
            self.task_queue.remove(self._uuid_to_qpos(uuid))
        return 'Success',200

    def _uuid_to_qpos(self,uuid):
        for idx,item in enumerate(list(self.task_queue.queue)):
            if str(item['uuid']) == uuid:
                pos = idx
                break
        return pos

    @_auth_required
    def remove_item(self):
        uuid=request.json['uuid']
        self.task_queue.remove(self._uuid_to_qpos(uuid))
        return 'Success',200

    @_auth_required
    def move_item(self):
        uuid = request.json['uuid']
        pos = request.json['pos']
        self.task_queue.move(self._uuid_to_qpos(uuid),new_index=pos)
        return 'Success',200

    def clear_queue(self):
        self.task_queue.clear()
        return 'Success',200

    def clear_history(self):
        del self.history[:]
        return 'Success',200

    def debug(self):
        state = request.json['state']
        self.app.logger.info(f'Setting queue debug state to {state}')
        self.queue_daemon.debug = state
        return 'Success',200

    def pause(self):
        state = request.json['state']
        self.app.logger.info(f'Setting queue paused state to {state}')
        self.queue_daemon.paused = state
        return 'Success',200

    def halt(self):
        self.app.logger.info(f'Halting all drivers and stopping QueueDaemon')
        # ToDo....
        return 'Success',200

    def init(self):
        # this kills the default werkzeug webserver output
        # log = logging.getLogger('werkzeug')
        #log.disabled = True

        self.app.logger.info('Spawning Daemons')
        self.queue_daemon.start()

        return 'Success',200

    def login(self):
        if not self._auth_enabled:
            return _auth_unavailable()

        credentials = request.get_json(silent=True)
        if not isinstance(credentials, dict):
            return jsonify({'msg': 'Expected a JSON object with username and password'}), 400
        username = credentials.get('username')
        password = credentials.get('password')
        if not isinstance(username, str) or not username.strip():
            return jsonify({'msg': 'Missing or invalid username'}), 400
        if not isinstance(password, str) or not password.strip():
            return jsonify({'msg': 'Missing or invalid password'}), 400
        try:
            username_matches = compare_digest(username.encode('utf-8'), self._auth_username)
            password_matches = compare_digest(password.encode('utf-8'), self._auth_password)
        except UnicodeEncodeError:
            return jsonify({'msg': 'Invalid credentials encoding'}), 400
        if not (username_matches and password_matches):
            return jsonify({'msg': 'Invalid username or password'}), 401

        self.app.logger.info('API login successful')
        token = create_access_token(identity=username)
        if isinstance(token, bytes):
            token = token.decode('utf-8')
        return jsonify(token=token), 200

    def get_server_time(self):
        now = datetime.datetime.now().strftime('%H:%M:%S - %y/%m/%d')
        return now


    @_auth_required
    def login_test(self):
        username = get_jwt_identity()
        self.app.logger.info(f'Login test for {username} successful')
        return 'Success',200



if __name__ =='__main__':

    from AFL.automation.APIServer.DummyDriver import DummyDriver
    server = APIServer('TestServer')
    server.add_standard_routes()
    server.create_queue(DummyDriver())
    server.run(host='0.0.0.0',debug=False)
