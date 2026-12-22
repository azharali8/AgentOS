export interface Attachment {name:string;content:string}
export const ACCEPTED_CONTEXT = '.txt,.md,.py,.js,.ts,.tsx,.jsx,.json,.csv,.yaml,.yml,.html,.css';
export async function readAttachment(file:File):Promise<Attachment> {
 const ext='.'+file.name.split('.').pop()?.toLowerCase();
 if(!ACCEPTED_CONTEXT.split(',').includes(ext)||file.name.startsWith('.')||/[\\/:]/.test(file.name))throw new Error('Choose a text or source file. PDF and binary files are not supported.');
 if(file.size>32768)throw new Error('Each file must be 32 KB or smaller.');
 const content=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
 if(content.includes('\0'))throw new Error('Binary files are not supported.');
 return {name:file.name,content};
}
export function shouldSubmit(key:string,shift:boolean,composing:boolean) {return key==='Enter'&&!shift&&!composing;}

export interface ParsedCreateProjectPrompt {
  name: string | null;
  instruction: string;
  autoStartTask: boolean;
}

const CREATE_PROJECT_PREFIX = /^(?:agent\s*os\s*[,:]?\s*)?(?:please\s+)?(?:create|new|scaffold|init(?:ialize)?|start)\s+(?:a\s+)?(?:new\s+)?project\b/i;
const PROJECT_NAME_FILLERS = new Set(['a', 'an', 'the', 'with', 'for', 'to', 'using', 'in', 'on', 'about', 'from', 'that', 'which', 'and', 'of', 'please']);

function _extractRemainingInstruction(afterName: string): string {
  const cleaned = afterName
    .replace(/^[\s,.:;\-]+/, '')
    .replace(/^(?:and\s+(?:then\s+)?|then\s+|please\s+)+/i, '')
    .replace(/[.!?\s]+$/, '')
    .trim();
  if (!cleaned || PROJECT_NAME_FILLERS.has(cleaned.toLowerCase())) {
    return '';
  }
  return cleaned;
}

export function parseCreateProjectPrompt(text: string): ParsedCreateProjectPrompt | null {
  const trimmed = text.trim();
  if (!CREATE_PROJECT_PREFIX.test(trimmed)) return null;

  const afterPrefix = trimmed.replace(CREATE_PROJECT_PREFIX, '').trim();

  const namedRe = /\b(?:named|name|called)\s+(?:["']([^"']+)["']|([a-zA-Z0-9_.\-]+))/i;
  const namedMatch = afterPrefix.match(namedRe);
  if (namedMatch && namedMatch.index !== undefined) {
    const raw = (namedMatch[1] ?? namedMatch[2] ?? '').trim().replace(/\s+/g, '-').replace(/[^a-zA-Z0-9_.\-]/g, '');
    if (raw && !PROJECT_NAME_FILLERS.has(raw.toLowerCase())) {
      const rest = afterPrefix.slice(namedMatch.index + namedMatch[0].length);
      const instruction = _extractRemainingInstruction(rest);
      return { name: raw, instruction, autoStartTask: instruction.length > 0 };
    }
  }

  const directMatch = afterPrefix.match(/^(?:["']([^"']+)["']|([a-zA-Z0-9_.\-]+))/);
  if (directMatch) {
    const raw = (directMatch[1] ?? directMatch[2] ?? '').trim().replace(/\s+/g, '-').replace(/[^a-zA-Z0-9_.\-]/g, '');
    if (raw && !PROJECT_NAME_FILLERS.has(raw.toLowerCase())) {
      const rest = afterPrefix.slice(directMatch[0].length);
      const instruction = _extractRemainingInstruction(rest);
      return { name: raw, instruction, autoStartTask: instruction.length > 0 };
    }
  }

  return { name: null, instruction: trimmed, autoStartTask: false };
}
