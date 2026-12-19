// Instruction: opcode[15:12], reserved zero[11:8], operand[7:0].
// Two cycles per instruction; SUB carry means no borrow. Logical ops preserve C.
module cpu8(input wire clk, rst_n,
            output wire [7:0] rom_addr, input wire [15:0] rom_data,
            output wire [7:0] data_addr, data_wdata, output wire data_we,
            input wire [7:0] data_rdata, output reg halted, fault);
    reg [7:0] pc, a;
    reg z,c,execute;
    reg [15:0] instruction;
    wire [7:0] operand=instruction[7:0];
    wire [3:0] opcode=instruction[15:12];
    wire [8:0] sum={1'b0,a}+{1'b0,operand};
    assign rom_addr=pc;
    assign data_addr=operand;
    assign data_wdata=a;
    assign data_we=execute && !halted && opcode==3 && instruction[11:8]==0;
    always @(posedge clk or negedge rst_n) begin
        if(!rst_n) begin pc<=0;a<=0;z<=1;c<=0;execute<=0;instruction<=0;halted<=0;fault<=0;end
        else if(!halted) begin
            if(!execute) begin instruction<=rom_data;pc<=pc+1'b1;execute<=1;end
            else begin
                execute<=0;
                if(instruction[11:8]!=0 || opcode==15) begin halted<=1;fault<=1;end
                else case(opcode)
                  0: ;
                  1: begin a<=operand;z<=operand==0;end
                  2: begin a<=data_rdata;z<=data_rdata==0;end
                  3: ;
                  4: begin a<=sum[7:0];c<=sum[8];z<=sum[7:0]==0;end
                  5: begin a<=a-operand;c<=a>=operand;z<=a==operand;end
                  6: begin a<=a&operand;z<=(a&operand)==0;end
                  7: begin a<=a|operand;z<=(a|operand)==0;end
                  8: begin a<=a^operand;z<=(a^operand)==0;end
                  9: pc<=operand;
                  10: if(z) pc<=operand;
                  11: if(!z) pc<=operand;
                  12: if(c) pc<=operand;
                  13: if(!c) pc<=operand;
                  14: halted<=1;
                  default: begin halted<=1;fault<=1;end
                endcase
            end
        end
    end
endmodule
