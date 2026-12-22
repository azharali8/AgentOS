const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
function load(file,requires={}){const exports={};vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname,file),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText,{exports,require:n=>requires[n]??(n==='lucide-react'?new Proxy({},{get:()=>props=>React.createElement('svg',props)}):require(n))});return exports;}
const {ProjectsSidebar}=load('../components/ProjectsSidebar.tsx');
const props={projects:[{project_id:'a',name:'Project A'},{project_id:'b',name:'Project B'}],conversations:[{project_id:'a',conversation_id:'ca',title:'Fix A tests'},{project_id:'b',conversation_id:'cb',title:'Private B work'}],activeProject:'a',activeConversation:'ca',busy:false,error:'',onProject(){},onConversation(){},onNewProject(){},onNewConversation(){},onRetry(){}};
test('Projects sidebar scopes conversations to the selected project',()=>{
 const html=renderToStaticMarkup(React.createElement(ProjectsSidebar,props));
 assert.match(html,/Fix A tests/);assert.doesNotMatch(html,/Private B work/);assert.match(html,/aria-current="page"/);assert.doesNotMatch(html,/Chat History/);
 const switched=renderToStaticMarkup(React.createElement(ProjectsSidebar,{...props,activeProject:'b',activeConversation:'cb'}));
 assert.match(switched,/Private B work/);assert.doesNotMatch(switched,/Fix A tests/);
});
test('Projects sidebar has recovery and empty states',()=>{
 assert.match(renderToStaticMarkup(React.createElement(ProjectsSidebar,{...props,projects:[],conversations:[]})),/Connect a repository/);
 const html=renderToStaticMarkup(React.createElement(ProjectsSidebar,{...props,busy:true,error:'Backend unavailable'}));
 assert.match(html,/role="alert"/);assert.match(html,/Retry/);assert.match(html,/disabled/);
});
test('release dashboard hides Live option without mounting the provider control',()=>{
 const noop=()=>null;
 const {DashboardView}=load('../components/DashboardView.tsx',{
 '../hooks/useTaskEventStream':{useTaskEventStream:()=>({events:[],isConnected:false,error:null})},
 './EngineeringStream':{EngineeringStream:noop},'./ModelSelector':{ModelSelector:noop},
 './ProjectsSidebar':{ProjectsSidebar},'../lib/engineering-stream':load('../lib/engineering-stream.ts'),
 '../lib/composer':load('../lib/composer.ts'),
 });
 const html=renderToStaticMarkup(React.createElement(DashboardView,{client:{},preferences:{theme:'light'},tasks:[],agents:[],currentUser:{role:'DEVELOPER'},onRefresh(){}}));
 assert.doesNotMatch(html,/Live temporarily unavailable|Live · unavailable/);
 assert.doesNotMatch(html,/Start Live Voice/);assert.match(html,/aria-label="Voice Input"/);
});
test('parseCreateProjectPrompt extracts project names for create-project prompts only',()=>{
 const {parseCreateProjectPrompt}=load('../lib/composer.ts');
 const norm=v=>v===null?null:{name:v.name,instruction:v.instruction,autoStartTask:v.autoStartTask};
 assert.deepEqual(norm(parseCreateProjectPrompt('Create a project named ChatbotAI')),{name:'ChatbotAI',instruction:'',autoStartTask:false});
 assert.deepEqual(norm(parseCreateProjectPrompt('create project name billing_v2')),{name:'billing_v2',instruction:'',autoStartTask:false});
 assert.deepEqual(norm(parseCreateProjectPrompt('Scaffold a new project called "my-app".')),{name:'my-app',instruction:'',autoStartTask:false});
 assert.deepEqual(norm(parseCreateProjectPrompt('Create a project named todo-api and build a FastAPI health endpoint')),{name:'todo-api',instruction:'build a FastAPI health endpoint',autoStartTask:true});
 assert.deepEqual(norm(parseCreateProjectPrompt('Create a project my-service to handle webhooks')),{name:'my-service',instruction:'to handle webhooks',autoStartTask:true});
 assert.deepEqual(norm(parseCreateProjectPrompt('Create a new project with FastAPI')),{name:null,instruction:'Create a new project with FastAPI',autoStartTask:false});
 assert.equal(parseCreateProjectPrompt('Create a FastAPI health endpoint in main.py'),null);
 assert.equal(parseCreateProjectPrompt('Fix the failing pytest in auth'),null);
});
